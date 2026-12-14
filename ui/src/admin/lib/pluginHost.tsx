import React, { useEffect, useState } from "react";
import * as jsxRuntime from "react/jsx-runtime";
import { AnimatePresence, motion } from "framer-motion";
import {
  AnimatedNumber,
  AreaStrip,
  EdButton,
  EditorialSelect,
  HelpTip,
  SlideSheet,
  ToggleSwitch,
} from "../components/EditorialPrimitives";
import { adminUrl, apiReq, apiUpload, copyText, formatDuration, type NavItem } from "./api";
import { useApp } from "./context";
import { errorMessage } from "./types";

export const PLUGIN_UI_API_VERSION = 1;

export interface AdminPluginHostBridge {
  readonly uiApiVersion: number;
  readonly React: typeof React;
  readonly jsxRuntime: typeof jsxRuntime;
  readonly framerMotion: {
    readonly motion: typeof motion;
    readonly AnimatePresence: typeof AnimatePresence;
  };
  readonly apiReq: typeof apiReq;
  readonly apiUpload: typeof apiUpload;
  readonly adminUrl: typeof adminUrl;
  readonly copyText: typeof copyText;
  readonly formatDuration: typeof formatDuration;
  readonly useApp: typeof useApp;
  readonly errorMessage: typeof errorMessage;
  readonly components: {
    readonly AnimatedNumber: typeof AnimatedNumber;
    readonly AreaStrip: typeof AreaStrip;
    readonly EdButton: typeof EdButton;
    readonly EditorialSelect: typeof EditorialSelect;
    readonly HelpTip: typeof HelpTip;
    readonly SlideSheet: typeof SlideSheet;
    readonly ToggleSwitch: typeof ToggleSwitch;
  };
}

export interface DynamicPluginComponentProps {
  host: AdminPluginHostBridge;
  navItem: NavItem;
}

interface DynamicPluginModuleExports {
  default?: React.ComponentType<DynamicPluginComponentProps>;
  PluginPage?: React.ComponentType<DynamicPluginComponentProps>;
  uiApiVersion?: number;
}

declare global {
  interface Window {
    __OOPZ_ADMIN_HOST__?: AdminPluginHostBridge;
  }
}

let cachedHost: AdminPluginHostBridge | null = null;
const moduleCache = new Map<string, React.ComponentType<DynamicPluginComponentProps>>();

export function getAdminPluginHost(): AdminPluginHostBridge {
  if (!cachedHost) {
    cachedHost = Object.freeze({
      uiApiVersion: PLUGIN_UI_API_VERSION,
      React,
      jsxRuntime,
      framerMotion: Object.freeze({ motion, AnimatePresence }),
      apiReq,
      apiUpload,
      adminUrl,
      copyText,
      formatDuration,
      useApp,
      errorMessage,
      components: Object.freeze({
        AnimatedNumber,
        AreaStrip,
        EdButton,
        EditorialSelect,
        HelpTip,
        SlideSheet,
        ToggleSwitch,
      }),
    });
  }
  return cachedHost;
}

export function installAdminPluginHost(): AdminPluginHostBridge {
  const host = getAdminPluginHost();
  window.__OOPZ_ADMIN_HOST__ = host;
  return host;
}

class PluginPageErrorBoundary extends React.Component<
  {
    pluginLabel: string;
    onRetry: () => void;
    children: React.ReactNode;
  },
  { error: Error | null }
> {
  constructor(props: { pluginLabel: string; onRetry: () => void; children: React.ReactNode }) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  render() {
    if (this.state.error) {
      return (
        <div className="ed-chapter">
          <section className="ed-cell" style={{ display: "grid", gap: 12, justifyItems: "start" }}>
            <div className="ed-label"><span>插件页面异常</span></div>
            <div style={{ fontSize: 15, fontWeight: 500, color: "var(--ink)" }}>
              「{this.props.pluginLabel}」页面渲染出错，已自动隔离以保护后台运行
            </div>
            <div style={{ fontFamily: "var(--font-mono)", fontSize: 12, color: "#ff6961", wordBreak: "break-all" }}>
              {this.state.error.message || "未知渲染异常"}
            </div>
            <EdButton
              size="sm"
              variant="primary"
              onClick={() => {
                this.setState({ error: null });
                this.props.onRetry();
              }}
            >
              重新加载页面
            </EdButton>
          </section>
        </div>
      );
    }
    return this.props.children;
  }
}

function PluginPageSkeleton({ label }: { label: string }) {
  return (
    <div className="ed-chapter" aria-busy="true" aria-label={`正在加载 ${label}`}>
      <div className="ed-chapter-bar">
        <div className="ed-chapter-bar__left">
          <div className="ed-skel" style={{ width: 132, height: 24, borderRadius: 8 }} />
        </div>
        <div className="ed-chapter-bar__actions">
          <div className="ed-skel" style={{ width: 72, height: 30, borderRadius: 999 }} />
        </div>
      </div>
      <div className="ed-grid ed-grid--3">
        {[0, 1, 2].map((idx) => (
          <div key={idx} className="ed-cell" style={{ display: "grid", gap: 12 }}>
            <div className="ed-skel" style={{ width: 78, height: 12, borderRadius: 6 }} />
            <div className="ed-skel" style={{ width: 96, height: 32, borderRadius: 8 }} />
          </div>
        ))}
      </div>
      <section className="ed-cell" style={{ display: "grid", gap: 12, minHeight: 220 }}>
        <div className="ed-skel" style={{ width: "36%", height: 14, borderRadius: 6 }} />
        <div className="ed-skel" style={{ width: "100%", height: 42, borderRadius: 10 }} />
        <div className="ed-skel" style={{ width: "92%", height: 42, borderRadius: 10 }} />
        <div className="ed-skel" style={{ width: "80%", height: 42, borderRadius: 10 }} />
      </section>
    </div>
  );
}

export function DynamicPluginPage({ item }: { item: NavItem }) {
  const { navigate } = useApp();
  const [reloadSeq, setReloadSeq] = useState(0);
  const [Component, setComponent] = useState<React.ComponentType<DynamicPluginComponentProps> | null>(
    () => (item.ui_module ? moduleCache.get(item.ui_module) ?? null : null)
  );
  const [loadError, setLoadError] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(() => !!(item.ui_module && !moduleCache.has(item.ui_module)));

  const declaredVersion = typeof item.ui_api_version === "number" ? item.ui_api_version : PLUGIN_UI_API_VERSION;
  const versionMismatch = declaredVersion !== PLUGIN_UI_API_VERSION;
  const moduleUrl = item.ui_module || "";

  useEffect(() => {
    installAdminPluginHost();
    if (!moduleUrl || versionMismatch) {
      setComponent(null);
      setLoading(false);
      return;
    }

    const cached = reloadSeq === 0 ? moduleCache.get(moduleUrl) : undefined;
    if (cached) {
      setComponent(() => cached);
      setLoadError("");
      setLoading(false);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setLoadError("");

    const importTarget =
      reloadSeq > 0
        ? `${moduleUrl}${moduleUrl.includes("?") ? "&" : "?"}_r=${reloadSeq}`
        : moduleUrl;

    import(/* @vite-ignore */ importTarget)
      .then((mod: DynamicPluginModuleExports) => {
        if (cancelled) return;
        if (typeof mod?.uiApiVersion === "number" && mod.uiApiVersion !== PLUGIN_UI_API_VERSION) {
          setLoadError(
            `插件模块要求宿主 UI 协议 v${mod.uiApiVersion}，当前管理后台为 v${PLUGIN_UI_API_VERSION}，请更新插件或主程序`
          );
          setComponent(null);
          setLoading(false);
          return;
        }
        const resolved = mod?.default || mod?.PluginPage;
        if (typeof resolved !== "function") {
          setLoadError("插件前端模块未导出有效页面组件（需默认导出或导出 PluginPage）");
          setComponent(null);
          setLoading(false);
          return;
        }
        moduleCache.set(moduleUrl, resolved);
        setComponent(() => resolved);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setLoadError(errorMessage(err, "加载插件前端模块失败"));
        setComponent(null);
        setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [moduleUrl, reloadSeq, versionMismatch]);

  if (!moduleUrl) {
    return (
      <div className="ed-empty" style={{ margin: "auto", display: "grid", gap: 12, justifyItems: "center" }}>
        <div>「{item.label}」页面由插件独立提供</div>
        <EdButton variant="primary" onClick={() => window.location.assign(item.href)}>
          打开插件页面
        </EdButton>
      </div>
    );
  }

  if (versionMismatch) {
    return (
      <div className="ed-chapter">
        <section className="ed-cell" style={{ display: "grid", gap: 12, justifyItems: "start" }}>
          <div className="ed-label"><span>UI 协议版本不兼容</span></div>
          <div style={{ fontSize: 15, fontWeight: 500, color: "var(--ink)" }}>
            「{item.label}」需要宿主 UI 协议 v{declaredVersion}，当前管理后台为 v{PLUGIN_UI_API_VERSION}
          </div>
          <div style={{ fontSize: 13, color: "var(--ink-faint)" }}>
            请前往插件市场升级该插件，或升级主程序到兼容版本。
          </div>
          <EdButton size="sm" variant="primary" onClick={() => navigate("plugins")}>
            前往插件管理
          </EdButton>
        </section>
      </div>
    );
  }

  if (loading) {
    return <PluginPageSkeleton label={item.label} />;
  }

  if (loadError || !Component) {
    return (
      <div className="ed-chapter">
        <section className="ed-cell" style={{ display: "grid", gap: 12, justifyItems: "start" }}>
          <div className="ed-label"><span>插件页面加载失败</span></div>
          <div style={{ fontSize: 15, fontWeight: 500, color: "var(--ink)" }}>
            无法加载「{item.label}」的前端模块
          </div>
          <div style={{ fontFamily: "var(--font-mono)", fontSize: 12, color: "#ff6961", wordBreak: "break-all" }}>
            {loadError || "模块组件为空"}
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            <EdButton size="sm" variant="primary" onClick={() => setReloadSeq((n) => n + 1)}>
              重试加载
            </EdButton>
            <EdButton size="sm" variant="ghost" onClick={() => navigate("plugins")}>
              返回插件页
            </EdButton>
          </div>
        </section>
      </div>
    );
  }

  return (
    <PluginPageErrorBoundary
      key={`${item.key}:${moduleUrl}:${reloadSeq}`}
      pluginLabel={item.label}
      onRetry={() => setReloadSeq((n) => n + 1)}
    >
      <Component host={getAdminPluginHost()} navItem={item} />
    </PluginPageErrorBoundary>
  );
}
