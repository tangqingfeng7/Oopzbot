import React, { useState } from "react";
import { EdButton } from "../../components/EditorialPrimitives";
import type { ProxyFormState, QrState } from "../../lib/types";

const PROXY_ALIASES: Record<string, string> = {
  clash: "http://127.0.0.1:7890",
  "clash-http": "http://127.0.0.1:7890",
  "clash-mixed": "http://127.0.0.1:7890",
  "clash-socks": "socks5://127.0.0.1:7891",
  mihomo: "http://127.0.0.1:7890",
  "mihomo-socks": "socks5://127.0.0.1:7891",
};

export function parseProxy(raw: unknown): ProxyFormState {
  const out: ProxyFormState = { mode: "direct", scheme: "http", host: "127.0.0.1", port: "7890" };
  if (raw === false) return out;
  const val = raw == null ? "" : String(raw).trim();
  if (val === "") {
    out.mode = "system";
    return out;
  }
  if (val.toLowerCase() === "direct") return out;
  let urlStr = PROXY_ALIASES[val.toLowerCase()] || val;
  if (!urlStr.includes("://")) urlStr = "http://" + urlStr;
  const m = urlStr.match(/^([a-zA-Z0-9]+):\/\/(?:[^@/]*@)?([^:/\s]+)(?::(\d+))?/);
  if (!m) return out;
  out.mode = "manual";
  out.scheme = m[1].toLowerCase().startsWith("socks") ? "socks5" : "http";
  out.host = m[2] || "127.0.0.1";
  out.port = m[3] || (out.scheme === "socks5" ? "7891" : "7890");
  return out;
}

export function SecretInput({
  value,
  onChange,
  placeholder,
  maxLength,
  disabled = false,
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  maxLength?: number;
  disabled?: boolean;
}) {
  const [show, setShow] = useState(false);
  return (
    <div className="ed-secret-row">
      <input
        className="ed-input"
        type={show ? "text" : "password"}
        value={value}
        maxLength={maxLength}
        placeholder={placeholder}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
      />
      <EdButton size="sm" variant="ghost" disabled={disabled} onClick={() => setShow((s) => !s)}>
        {show ? "隐藏" : "显示"}
      </EdButton>
    </div>
  );
}

export function QrLoginPanel({
  qr,
  onRefresh,
  onSave,
  saveDisabled = false,
}: {
  qr: QrState;
  onRefresh: () => void;
  onSave: () => void;
  saveDisabled?: boolean;
}) {
  return (
    <div
      style={{
        display: "flex",
        gap: 18,
        alignItems: "center",
        flexWrap: "wrap",
        padding: 14,
        borderRadius: 14,
        border: "1px solid var(--rule)",
        background: "rgba(0,0,0,0.2)",
      }}
    >
      <div
        style={{
          width: 148,
          height: 148,
          borderRadius: 12,
          border: "1px solid var(--rule)",
          display: "grid",
          placeItems: "center",
          background: "rgba(0,0,0,0.35)",
          flexShrink: 0,
          overflow: "hidden",
        }}
      >
        {qr.img ? (
          <img
            src={qr.img}
            alt="QR"
            style={{ width: 136, height: 136, borderRadius: 8, background: "#fff", padding: 4 }}
          />
        ) : (
          <span className="ed-mono-sub" style={{ margin: 0 }}>QR</span>
        )}
      </div>
      <div style={{ display: "grid", gap: 8 }}>
        <div style={{ display: "flex", gap: 8 }}>
          <EdButton size="sm" variant="primary" disabled={qr.busy} onClick={onRefresh}>
            刷新二维码
          </EdButton>
          <EdButton size="sm" variant="ghost" disabled={!qr.canSave || saveDisabled} onClick={onSave}>
            保存生效
          </EdButton>
        </div>
        <div style={{ fontSize: 12, color: "var(--ink-faint)" }}>{qr.status}</div>
        <div style={{ fontSize: 12, color: qr.accountOk ? "var(--ok)" : "var(--ink-soft)" }}>
          账号：{qr.account}
        </div>
        {qr.link && (
          <a href={qr.link} target="_blank" rel="noreferrer" style={{ color: "var(--gold)", fontSize: 12 }}>
            打开二维码链接
          </a>
        )}
      </div>
    </div>
  );
}
