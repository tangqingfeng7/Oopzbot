import React from "react";
import { EdButton, EditorialSelect, ToggleSwitch } from "../../components/EditorialPrimitives";
import type {
  ConfigValuesMap,
  ConfiguredSecrets,
  OopzProxyStatus,
  ProxyFormState,
  QrState,
} from "../../lib/types";
import { QrLoginPanel, SecretInput } from "./ConfigFields";

export function MusicPlatformTab({
  vals,
  configured,
  setField,
  proxy,
  setProxy,
  oopzProxy,
  areaHint,
  oopzPwd,
  setOopzPwd,
  oopzStatus,
  onLoginOopz,
  neteaseQr,
  biliQr,
  onStartQr,
  onSaveConfig,
  saveDisabled = false,
  envLocked = {},
}: {
  vals: ConfigValuesMap;
  configured: ConfiguredSecrets;
  setField: (path: string, value: string | number | boolean) => void;
  proxy: ProxyFormState;
  setProxy: React.Dispatch<React.SetStateAction<ProxyFormState>>;
  oopzProxy: OopzProxyStatus | null;
  areaHint: string;
  oopzPwd: string;
  setOopzPwd: (v: string) => void;
  oopzStatus: string;
  onLoginOopz: () => void;
  neteaseQr: QrState;
  biliQr: QrState;
  onStartQr: (platform: "netease" | "bilibili") => void;
  onSaveConfig: () => void;
  saveDisabled?: boolean;
  envLocked?: Record<string, string>;
}) {
  const lockTag = (path: string) =>
    envLocked[path] ? <span className="ed-env-lock">({envLocked[path]})</span> : null;
  const proxyLocked = Boolean(envLocked["oopz.proxy"]);
  return (
    <>
      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>OOPZ 与代理</span>
        </div>
        {oopzProxy?.restart_required && (
          <div
            className="ed-mono-sub"
            style={{
              marginBottom: 16,
              padding: "10px 12px",
              borderRadius: 6,
              border: "1px solid var(--ed-warning, #d97706)",
              background: "rgba(217, 119, 6, 0.08)",
            }}
          >
            OOPZ 代理已保存为 {oopzProxy.saved_label}，当前会话实际使用 {oopzProxy.active_label}，重启服务后生效。
          </div>
        )}
        <div className="ed-form-grid">
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">OOPZ 账号密码登录</label>
            <div className="ed-secret-row" style={{ flexWrap: "wrap" }}>
              <input
                className="ed-input"
                style={{ flex: "1 1 180px" }}
                value={String(vals["oopz.login_phone"] ?? "")}
                placeholder="手机号；留空用配置"
                onChange={(e) => setField("oopz.login_phone", e.target.value)}
              />
              <input
                className="ed-input"
                style={{ flex: "1 1 180px" }}
                type="password"
                value={oopzPwd}
                placeholder={configured.oopz_password ? "已配置，留空用配置" : "密码"}
                onChange={(e) => setOopzPwd(e.target.value)}
              />
              <EdButton size="sm" variant="primary" onClick={onLoginOopz}>
                登录并获取
              </EdButton>
            </div>
            {oopzStatus && <div className="ed-mono-sub" style={{ marginTop: 4 }}>{oopzStatus}</div>}
          </div>
          <div className="ed-field">
            <label className="ed-field__label">默认区域 ID</label>
            <input
              className="ed-input"
              value={String(vals["oopz.default_area"] ?? "")}
              onChange={(e) => setField("oopz.default_area", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">默认频道 ID</label>
            <input
              className="ed-input"
              value={String(vals["oopz.default_channel"] ?? "")}
              onChange={(e) => setField("oopz.default_channel", e.target.value)}
            />
          </div>
          {areaHint && (
            <div
              className="ed-field ed-field--wide"
              style={{ fontFamily: "var(--font-mono)", fontSize: 11.5, color: "var(--ink-faint)" }}
            >
              {areaHint}
            </div>
          )}
          <div className="ed-field">
            <label className="ed-field__label">代理模式（重启后生效）{lockTag("oopz.proxy")}</label>
            <EditorialSelect
              disabled={proxyLocked}
              value={proxy.mode}
              onChange={(m) => setProxy((p) => ({ ...p, mode: m }))}
              options={[
                { value: "direct", label: "关闭（直连）" },
                { value: "system", label: "系统代理" },
                { value: "manual", label: "手动指定" },
              ]}
            />
          </div>
          {proxy.mode === "manual" && (
            <>
              <div className="ed-field">
                <label className="ed-field__label">代理协议</label>
                <EditorialSelect
                  disabled={proxyLocked}
                  value={proxy.scheme}
                  onChange={(s) => setProxy((p) => ({ ...p, scheme: s }))}
                  options={[
                    { value: "http", label: "HTTP" },
                    { value: "socks5", label: "SOCKS5" },
                  ]}
                />
              </div>
              <div className="ed-field">
                <label className="ed-field__label">代理地址</label>
                <input
                  className="ed-input"
                  disabled={proxyLocked}
                  value={proxy.host}
                  onChange={(e) => setProxy((p) => ({ ...p, host: e.target.value }))}
                />
              </div>
              <div className="ed-field">
                <label className="ed-field__label">代理端口</label>
                <input
                  className="ed-input"
                  type="number"
                  min={1}
                  max={65535}
                  disabled={proxyLocked}
                  value={proxy.port}
                  onChange={(e) => setProxy((p) => ({ ...p, port: e.target.value }))}
                />
              </div>
            </>
          )}
        </div>
      </section>

      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>网易云音乐</span>
        </div>
        <div className="ed-form-grid">
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">API 地址{lockTag("netease.base_url")}</label>
            <input
              className="ed-input"
              disabled={Boolean(envLocked["netease.base_url"])}
              value={String(vals["netease.base_url"] ?? "")}
              onChange={(e) => setField("netease.base_url", e.target.value)}
            />
          </div>
          <div className="ed-field ed-field--wide">
            <QrLoginPanel qr={neteaseQr} onRefresh={() => onStartQr("netease")} onSave={onSaveConfig} saveDisabled={saveDisabled} />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">音频超时（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["netease.audio_download_timeout"] ?? "")}
              onChange={(e) => setField("netease.audio_download_timeout", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">重试次数</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["netease.audio_download_retries"] ?? "")}
              onChange={(e) => setField("netease.audio_download_retries", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">音质</label>
            <input
              className="ed-input"
              value={String(vals["netease.audio_quality"] ?? "")}
              placeholder="standard / exhigh"
              onChange={(e) => setField("netease.audio_quality", e.target.value)}
            />
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">网易云 Cookie</label>
            <SecretInput
              value={String(vals["netease.cookie"] ?? "")}
              placeholder={configured.netease_cookie ? "已配置，留空表示不修改" : "未配置"}
              onChange={(v) => setField("netease.cookie", v)}
            />
          </div>
        </div>
      </section>

      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>播放与语音推流</span>
        </div>
        <div className="ed-form-grid">
          <div className="ed-field" style={{ alignSelf: "end" }}>
            <div className="ed-switch-row" style={{ borderBottom: "none", padding: "7px 0" }}>
              <span className="ed-field__label">队列播完自动随机</span>
              <ToggleSwitch
                checked={!!vals["music.auto_play_enabled"]}
                onChange={(v) => setField("music.auto_play_enabled", v)}
              />
            </div>
          </div>
          <div className="ed-field">
            <label className="ed-field__label">默认音量 (0-100)</label>
            <input
              className="ed-input"
              type="number"
              min={0}
              max={100}
              value={String(vals["music.default_volume"] ?? "")}
              onChange={(e) => setField("music.default_volume", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">Agora App ID（重启后生效）{lockTag("oopz.agora_app_id")}</label>
            <input
              className="ed-input"
              disabled={Boolean(envLocked["oopz.agora_app_id"])}
              value={String(vals["oopz.agora_app_id"] ?? "")}
              onChange={(e) => setField("oopz.agora_app_id", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">浏览器启动超时（秒，重启后生效）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["oopz.agora_init_timeout"] ?? "")}
              onChange={(e) => setField("oopz.agora_init_timeout", e.target.value)}
            />
          </div>
        </div>
      </section>

      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>QQ 音乐</span>
        </div>
        <div className="ed-form-grid">
          <div className="ed-field ed-field--wide">
            <div className="ed-switch-row" style={{ borderBottom: "none", padding: "4px 0" }}>
              <span className="ed-field__label">启用 QQ 音乐</span>
              <ToggleSwitch
                checked={!!vals["qq_music.enabled"]}
                onChange={(v) => setField("qq_music.enabled", v)}
              />
            </div>
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">API 地址</label>
            <input
              className="ed-input"
              value={String(vals["qq_music.base_url"] ?? "")}
              onChange={(e) => setField("qq_music.base_url", e.target.value)}
            />
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">Cookie</label>
            <SecretInput
              value={String(vals["qq_music.cookie"] ?? "")}
              placeholder={configured.qq_cookie ? "已配置，留空表示不修改" : "未配置"}
              onChange={(v) => setField("qq_music.cookie", v)}
            />
          </div>
        </div>
      </section>

      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>B 站音乐</span>
        </div>
        <div className="ed-form-grid">
          <div className="ed-field ed-field--wide">
            <div className="ed-switch-row" style={{ borderBottom: "none", padding: "4px 0" }}>
              <span className="ed-field__label">启用 B 站音乐</span>
              <ToggleSwitch
                checked={!!vals["bilibili_music.enabled"]}
                onChange={(v) => setField("bilibili_music.enabled", v)}
              />
            </div>
          </div>
          <div className="ed-field ed-field--wide">
            <QrLoginPanel qr={biliQr} onRefresh={() => onStartQr("bilibili")} onSave={onSaveConfig} saveDisabled={saveDisabled} />
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">Cookie</label>
            <SecretInput
              value={String(vals["bilibili_music.cookie"] ?? "")}
              placeholder={configured.bili_cookie ? "已配置，留空表示不修改" : "未配置"}
              onChange={(v) => setField("bilibili_music.cookie", v)}
            />
          </div>
        </div>
      </section>
    </>
  );
}
