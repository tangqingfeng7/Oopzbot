import React from "react";
import { HelpTip, ToggleSwitch } from "../../components/EditorialPrimitives";
import type { ConfigValuesMap, ConfiguredSecrets } from "../../lib/types";
import { SecretInput } from "./ConfigFields";

export function BasicConfigTab({
  vals,
  configured,
  setField,
}: {
  vals: ConfigValuesMap;
  configured: ConfiguredSecrets;
  setField: (path: string, value: string | number | boolean) => void;
}) {
  return (
    <>
      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>访问与安全</span>
        </div>
        <div className="ed-form-grid">
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">播放器 URL</label>
            <input
              className="ed-input"
              value={String(vals["web_player.url"] ?? "")}
              placeholder="http://127.0.0.1:8080"
              onChange={(e) => setField("web_player.url", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">监听地址</label>
            <input
              className="ed-input"
              value={String(vals["web_player.host"] ?? "")}
              onChange={(e) => setField("web_player.host", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">监听端口</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["web_player.port"] ?? "")}
              onChange={(e) => setField("web_player.port", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">播放器 Token TTL（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["web_player.token_ttl_seconds"] ?? "")}
              onChange={(e) => setField("web_player.token_ttl_seconds", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">播放器 Cookie MaxAge（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["web_player.cookie_max_age_seconds"] ?? "")}
              onChange={(e) => setField("web_player.cookie_max_age_seconds", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label ed-label-inline">
              <span>后台路径前缀</span>
              <HelpTip
                label="后台路径前缀"
                text="默认 /admin。改为随机路径（如 /ops-9f3k）后，公网访问 /admin 会直接返回 404，用于单端口或无 Nginx 部署隐藏后台入口。"
              />
            </label>
            <input
              className="ed-input"
              value={String(vals["web_player.admin_path"] ?? "")}
              placeholder="/admin"
              onChange={(e) => setField("web_player.admin_path", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">后台会话 TTL（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["web_player.admin_session_ttl_seconds"] ?? "")}
              onChange={(e) => setField("web_player.admin_session_ttl_seconds", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">空闲释放链接（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["web_player.link_idle_release_seconds"] ?? "")}
              onChange={(e) => setField("web_player.link_idle_release_seconds", e.target.value)}
            />
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">后台新密码</label>
            <SecretInput
              value={String(vals["web_player.admin_password"] ?? "")}
              placeholder={configured.admin_password ? "已配置，留空表示不修改" : "未配置"}
              onChange={(v) => setField("web_player.admin_password", v)}
            />
          </div>
        </div>
        <div style={{ marginTop: 14 }}>
          <div className="ed-switch-row">
            <span className="ed-field__label">点歌时发送 Web 播放器链接</span>
            <ToggleSwitch
              checked={!!vals["web_player.send_link_enabled"]}
              onChange={(v) => setField("web_player.send_link_enabled", v)}
            />
          </div>
          <div className="ed-switch-row">
            <span className="ed-field__label">播放器 Cookie Secure</span>
            <ToggleSwitch
              checked={!!vals["web_player.cookie_secure"]}
              onChange={(v) => setField("web_player.cookie_secure", v)}
            />
          </div>
          <div className="ed-switch-row" style={{ borderBottom: "none" }}>
            <span className="ed-field__label">后台 Cookie Secure</span>
            <ToggleSwitch
              checked={!!vals["web_player.admin_cookie_secure"]}
              onChange={(v) => setField("web_player.admin_cookie_secure", v)}
            />
          </div>
        </div>
      </section>

      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>Redis</span>
        </div>
        <div className="ed-form-grid">
          <div className="ed-field">
            <label className="ed-field__label">Redis Host</label>
            <input
              className="ed-input"
              value={String(vals["redis.host"] ?? "")}
              onChange={(e) => setField("redis.host", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">Redis Port</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["redis.port"] ?? "")}
              onChange={(e) => setField("redis.port", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">Redis DB</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["redis.db"] ?? "")}
              onChange={(e) => setField("redis.db", e.target.value)}
            />
          </div>
          <div className="ed-field" style={{ alignSelf: "end" }}>
            <div className="ed-switch-row" style={{ borderBottom: "none", padding: "7px 0" }}>
              <span className="ed-field__label">decode_responses</span>
              <ToggleSwitch
                checked={!!vals["redis.decode_responses"]}
                onChange={(v) => setField("redis.decode_responses", v)}
              />
            </div>
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">Redis 密码</label>
            <SecretInput
              value={String(vals["redis.password"] ?? "")}
              placeholder={configured.redis_password ? "已配置，留空表示不修改" : "未配置"}
              onChange={(v) => setField("redis.password", v)}
            />
          </div>
        </div>
      </section>
    </>
  );
}
