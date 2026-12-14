import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { motion } from "framer-motion";
import {
  AnimatedNumber,
  EdButton,
  EditorialSelect,
  SlideSheet,
  ToggleSwitch,
} from "../components/EditorialPrimitives";
import { apiReq } from "../lib/api";
import { useApp } from "../lib/context";
import {
  errorMessage,
  type InstalledPluginItem,
  type LoadedPlugin,
  type MarketActionResponse,
  type MarketCatalogResponse,
  type MarketPluginItem,
  type MarketSettings,
  type MarketSettingsResponse,
  type MarketSourceError,
  type MarketSourceItem,
  type MarketUpdateAllResponse,
  type PluginConfigResponse,
  type PluginConfigSaveResponse,
  type PluginConfigSchema,
  type PluginsListResponse,
  type SchemaFieldDef,
} from "../lib/types";

type ActiveTab = "installed" | "market";
type MarketFilter = "all" | "updatable" | "uninstalled";

function formatBytes(size: number): string {
  if (!Number.isFinite(size) || size <= 0) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(2)} MB`;
}

function normalizeSchemaProperties(
  schema: PluginConfigSchema | SchemaFieldDef | null,
): Record<string, SchemaFieldDef> | null {
  if (!schema || typeof schema !== "object") return null;
  if (schema.properties && typeof schema.properties === "object") {
    return schema.properties;
  }
  const fields = "fields" in schema ? schema.fields : undefined;
  if (Array.isArray(fields) && fields.length > 0) {
    const props: Record<string, SchemaFieldDef> = {};
    for (const field of fields) {
      if (!field || typeof field !== "object" || !field.name) continue;
      const type = field.type === "string[]" || field.type === "list" ? "array" : field.type || "string";
      props[String(field.name)] = {
        type,
        title: field.description || field.name,
        description: field.constraint ? `${field.name} · ${field.constraint}` : field.name,
        enum: Array.isArray(field.choices) ? field.choices : undefined,
        default: field.default,
      };
    }
    return Object.keys(props).length > 0 ? props : null;
  }
  return null;
}

function SchemaFields({
  schema,
  value,
  onChange,
}: {
  schema: PluginConfigSchema | SchemaFieldDef;
  value: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
}) {
  const props = normalizeSchemaProperties(schema);
  if (!props || typeof props !== "object") {
    return null;
  }

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {Object.entries(props).map(([key, rawMeta]) => {
        const meta: SchemaFieldDef = rawMeta || {};
        const fieldType = Array.isArray(meta.type) ? meta.type.find((t) => t !== "null") : meta.type;
        const label = meta.title || key;
        const cur = value?.[key];

        if (fieldType === "object" && meta.properties) {
          return (
            <fieldset key={key} style={{ border: "1px solid var(--rule)", borderRadius: 12, padding: 16, margin: 0 }}>
              <legend style={{ padding: "0 8px", fontFamily: "var(--font-mono)", fontSize: 11, color: "var(--gold)" }}>
                {label}
              </legend>
              <SchemaFields
                schema={meta}
                value={typeof cur === "object" && cur !== null ? (cur as Record<string, unknown>) : {}}
                onChange={(sub) => onChange({ ...value, [key]: sub })}
              />
            </fieldset>
          );
        }

        if (fieldType === "boolean") {
          return (
            <div key={key} className="ed-switch-row">
              <div>
                <div className="ed-field__label">{label}</div>
                {meta.description && <div style={{ fontSize: 11.5, color: "var(--ink-faint)" }}>{meta.description}</div>}
              </div>
              <ToggleSwitch checked={!!cur} onChange={(v) => onChange({ ...value, [key]: v })} />
            </div>
          );
        }

        if (Array.isArray(meta.enum) && meta.enum.length > 0) {
          return (
            <div key={key} className="ed-field">
              <label className="ed-field__label">{label}</label>
              <EditorialSelect
                value={String(cur ?? "")}
                onChange={(v) => onChange({ ...value, [key]: v })}
                options={meta.enum.map((opt) => ({ value: String(opt), label: String(opt) }))}
              />
              {meta.description && <div style={{ fontSize: 11.5, color: "var(--ink-faint)", marginTop: 4 }}>{meta.description}</div>}
            </div>
          );
        }

        if (fieldType === "integer" || fieldType === "number") {
          return (
            <div key={key} className="ed-field">
              <label className="ed-field__label">{label}</label>
              <input
                className="ed-input"
                type="number"
                value={cur == null ? "" : String(cur)}
                onChange={(e) => {
                  const n = e.target.value === "" ? "" : Number(e.target.value);
                  onChange({ ...value, [key]: typeof n === "number" && Number.isFinite(n) ? n : e.target.value });
                }}
              />
              {meta.description && <div style={{ fontSize: 11.5, color: "var(--ink-faint)", marginTop: 4 }}>{meta.description}</div>}
            </div>
          );
        }

        if (fieldType === "array" || fieldType === "object") {
          return (
            <div key={key} className="ed-field">
              <label className="ed-field__label">{label}</label>
              <textarea
                className="ed-textarea ed-input--mono"
                rows={4}
                value={typeof cur === "string" ? cur : JSON.stringify(cur ?? (fieldType === "array" ? [] : {}), null, 2)}
                onChange={(e) => {
                  try {
                    onChange({ ...value, [key]: JSON.parse(e.target.value) });
                  } catch {
                    onChange({ ...value, [key]: e.target.value });
                  }
                }}
              />
              {meta.description && <div style={{ fontSize: 11.5, color: "var(--ink-faint)", marginTop: 4 }}>{meta.description}</div>}
            </div>
          );
        }

        const isSecret = /password|secret|token|cookie|key|certificate/i.test(key);
        return (
          <div key={key} className="ed-field">
            <label className="ed-field__label">{label}</label>
            <input
              className="ed-input"
              type={isSecret ? "password" : "text"}
              value={cur == null ? "" : String(cur)}
              onChange={(e) => onChange({ ...value, [key]: e.target.value })}
            />
            {meta.description && <div style={{ fontSize: 11.5, color: "var(--ink-faint)", marginTop: 4 }}>{meta.description}</div>}
          </div>
        );
      })}
    </div>
  );
}

function TableSkeleton({ rows = 3 }: { rows?: number }) {
  return (
    <div style={{ padding: "18px 24px", display: "grid", gap: 12 }}>
      {Array.from({ length: rows }).map((_, idx) => (
        <div key={idx} className="ed-skel" style={{ width: `${100 - idx * 6}%`, height: 42, borderRadius: 10 }} />
      ))}
    </div>
  );
}

function MarketGridSkeleton() {
  return (
    <div className="ed-grid ed-grid--2">
      {[0, 1, 2, 3].map((idx) => (
        <div key={idx} className="ed-cell" style={{ display: "grid", gap: 12 }}>
          <div style={{ display: "flex", justifyContent: "space-between", gap: 12 }}>
            <div className="ed-skel" style={{ width: "42%", height: 18, borderRadius: 6 }} />
            <div className="ed-skel ed-skel--pill" style={{ width: 64, height: 22 }} />
          </div>
          <div className="ed-skel" style={{ width: "90%", height: 14, borderRadius: 6 }} />
          <div className="ed-skel" style={{ width: "68%", height: 14, borderRadius: 6 }} />
          <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
            <div className="ed-skel ed-skel--pill" style={{ width: 72, height: 30 }} />
            <div className="ed-skel ed-skel--pill" style={{ width: 64, height: 30 }} />
          </div>
        </div>
      ))}
    </div>
  );
}

export function PluginsPage() {
  const { setStatus, toast, confirm, refreshPluginNav } = useApp();

  const [tab, setTab] = useState<ActiveTab>("installed");
  const [initialLoading, setInitialLoading] = useState(true);
  const [loaded, setLoaded] = useState<LoadedPlugin[]>([]);
  const [installed, setInstalled] = useState<InstalledPluginItem[]>([]);
  const [desired, setDesired] = useState<string[]>([]);
  const [available, setAvailable] = useState<string[]>([]);
  const [pluginsDir, setPluginsDir] = useState("");

  // 插件市场状态
  const [marketLoading, setMarketLoading] = useState(false);
  const [marketLoadedOnce, setMarketLoadedOnce] = useState(false);
  const [marketPlugins, setMarketPlugins] = useState<MarketPluginItem[]>([]);
  const [marketSources, setMarketSources] = useState<MarketSourceItem[]>([]);
  const [sourceErrors, setSourceErrors] = useState<MarketSourceError[]>([]);
  const [searchQuery, setSearchQuery] = useState("");
  const [sourceFilter, setSourceFilter] = useState("");
  const [sourceCatalog, setSourceCatalog] = useState<{ id: string; plugins: MarketPluginItem[] } | null>(null);
  const [marketFilter, setMarketFilter] = useState<MarketFilter>("all");
  const [busyIds, setBusyIds] = useState<Record<string, string>>({});
  const [updatingAll, setUpdatingAll] = useState(false);
  const [batchResult, setBatchResult] = useState<MarketUpdateAllResponse | null>(null);

  // 配置编辑抽屉
  const [editName, setEditName] = useState<string | null>(null);
  const [editSchema, setEditSchema] = useState<PluginConfigSchema | null>(null);
  const [editObj, setEditObj] = useState<Record<string, unknown>>({});
  const [rawJson, setRawJson] = useState("{}");
  const [editLoading, setEditLoading] = useState(false);
  const [editLoaded, setEditLoaded] = useState(false);
  const [editLoadError, setEditLoadError] = useState("");
  const [editSaving, setEditSaving] = useState(false);
  const editorSeqRef = useRef(0);

  // 删除插件抽屉
  const [removeTarget, setRemoveTarget] = useState<{ name: string; origin: string } | null>(null);
  const [purgeConfig, setPurgeConfig] = useState(false);
  const [removing, setRemoving] = useState(false);

  // 仓库源设置抽屉
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [marketSettings, setMarketSettings] = useState<MarketSettings | null>(null);

  const setPluginBusy = (id: string, label: string | null) => {
    setBusyIds((prev) => {
      const next = { ...prev };
      if (label) next[id] = label;
      else delete next[id];
      return next;
    });
  };

  const loadInstalled = useCallback(async () => {
    try {
      const data = await apiReq<PluginsListResponse>("/admin/api/plugins");
      setLoaded(data.loaded || []);
      setInstalled(data.installed || []);
      setAvailable(data.available || []);
      setDesired(data.desired_plugins || []);
      setPluginsDir(data.plugins_dir || "");
      setStatus("已同步", "success");
    } catch (e: unknown) {
      setStatus("加载失败", "error");
      toast(errorMessage(e, "加载插件列表失败"), "error");
    } finally {
      setInitialLoading(false);
    }
  }, [setStatus, toast]);

  const loadMarket = useCallback(
    async (forceRefresh = false) => {
      setMarketLoading(true);
      try {
        const query = forceRefresh ? "?refresh=1" : "";
        const data = await apiReq<MarketCatalogResponse>(`/admin/api/plugins/market${query}`);
        setMarketPlugins(data.plugins || []);
        setMarketSources(data.sources || []);
        setSourceErrors(data.source_errors || []);
        setMarketLoadedOnce(true);
      } catch (e: unknown) {
        toast(errorMessage(e, "获取插件市场目录失败"), "error");
      } finally {
        setMarketLoading(false);
      }
    },
    [toast],
  );

  useEffect(() => {
    loadInstalled();
    loadMarket(false);
  }, [loadInstalled, loadMarket]);

  useEffect(() => {
    if (!sourceFilter || tab !== "market") return;
    const controller = new AbortController();
    setSourceCatalog(null);
    apiReq<MarketCatalogResponse>(
      `/admin/api/plugins/market?source=${encodeURIComponent(sourceFilter)}`,
      { signal: controller.signal },
    ).then((data) => {
      if (controller.signal.aborted) return;
      setSourceCatalog({ id: sourceFilter, plugins: data.plugins || [] });
      setSourceErrors(data.source_errors || []);
    }).catch((e: unknown) => {
      if (controller.signal.aborted) return;
      setSourceCatalog({ id: sourceFilter, plugins: [] });
      toast(errorMessage(e, "获取仓库目录失败"), "error");
    });
    return () => controller.abort();
  }, [sourceFilter, tab, marketPlugins, toast]);

  const marketById = useMemo(() => {
    const map = new Map<string, MarketPluginItem>();
    for (const item of marketPlugins) {
      if (!map.has(item.id)) map.set(item.id, item);
    }
    return map;
  }, [marketPlugins]);

  const updatableCount = useMemo(
    () => marketPlugins.filter((item) => item.update_available).length,
    [marketPlugins],
  );

  const installedSummary = useMemo(() => {
    const cloudCount = installed.filter((p) => p.origin === "market").length;
    const localCount = installed.filter((p) => p.origin !== "market").length;
    return { total: installed.length, cloudCount, localCount };
  }, [installed]);

  const filteredMarket = useMemo(() => {
    const kw = searchQuery.trim().toLowerCase();
    const plugins = sourceFilter ? sourceCatalog?.plugins || [] : marketPlugins;
    return plugins.filter((item) => {
      if (marketFilter === "updatable" && !item.update_available) return false;
      if (marketFilter === "uninstalled" && item.installed) return false;
      if (!kw) return true;
      const haystack = [
        item.id,
        item.name,
        item.description,
        item.author,
        ...(item.tags || []),
        ...(item.commands || []),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(kw);
    });
  }, [marketPlugins, sourceCatalog, searchQuery, sourceFilter, marketFilter]);

  const loadOne = async (name: string) => {
    setPluginBusy(name, "启用中");
    try {
      await apiReq(`/admin/api/plugins/${encodeURIComponent(name)}/load`, { method: "POST", body: "{}" });
      toast(`已启用：${name}`, "success");
      await Promise.all([loadInstalled(), loadMarket(false), refreshPluginNav()]);
    } catch (e: unknown) {
      toast(errorMessage(e, "启用插件失败"), "error");
      await loadInstalled();
    } finally {
      setPluginBusy(name, null);
    }
  };

  const unloadOne = async (name: string, action = "停用") => {
    const ok = await confirm(`${action}插件`, `确认${action}「${name}」？（保留本地插件文件与配置）`, {
      okText: `确认${action}`,
    });
    if (!ok) return;
    setPluginBusy(name, `${action}中`);
    try {
      await apiReq(`/admin/api/plugins/${encodeURIComponent(name)}/unload`, { method: "POST", body: "{}" });
      toast(`已${action}：${name}`, "warning");
      await Promise.all([loadInstalled(), loadMarket(false), refreshPluginNav()]);
    } catch (e: unknown) {
      toast(errorMessage(e, `${action}插件失败`), "error");
    } finally {
      setPluginBusy(name, null);
    }
  };

  const reloadOne = async (name: string) => {
    setPluginBusy(name, "重载中");
    try {
      await apiReq(`/admin/api/plugins/${encodeURIComponent(name)}/reload-config`, { method: "POST", body: "{}" });
      toast(`配置已重载：${name}`, "success");
    } catch (e: unknown) {
      toast(errorMessage(e, "重载插件配置失败"), "error");
    } finally {
      setPluginBusy(name, null);
    }
  };

  const installFromMarket = async (item: MarketPluginItem) => {
    setPluginBusy(item.id, "安装中");
    try {
      const res = await apiReq<MarketActionResponse>("/admin/api/plugins/market/install", {
        method: "POST",
        body: JSON.stringify({ plugin_id: item.id, source_id: item.source_id }),
      });
      if (res.loaded) {
        toast(res.message || `已安装并启用：${item.id}`, "success");
      } else {
        toast(res.message || `已安装 ${item.id}，请补充配置后启用`, "warning");
      }
      await Promise.all([loadInstalled(), loadMarket(false), refreshPluginNav()]);
      if (res.installed && !res.loaded) {
        await openEditor(item.id);
      }
    } catch (e: unknown) {
      toast(errorMessage(e, `安装 ${item.id} 失败`), "error");
    } finally {
      setPluginBusy(item.id, null);
    }
  };

  const updateOne = async (pluginId: string) => {
    setPluginBusy(pluginId, "升级中");
    try {
      const res = await apiReq<MarketActionResponse>(
        `/admin/api/plugins/${encodeURIComponent(pluginId)}/update`,
        {
          method: "POST",
          body: JSON.stringify({}),
        },
      );
      toast(res.message || `已升级：${pluginId}`, "success");
      await Promise.all([loadInstalled(), loadMarket(true), refreshPluginNav()]);
    } catch (e: unknown) {
      toast(errorMessage(e, `升级 ${pluginId} 失败`), "error");
      await Promise.all([loadInstalled(), loadMarket(false)]);
    } finally {
      setPluginBusy(pluginId, null);
    }
  };

  const updateAll = async () => {
    if (updatableCount === 0) return;
    const ok = await confirm(
      "一键升级插件",
      `确认升级全部 ${updatableCount} 个有可用更新的云端插件？若某个新版本加载失败将自动回滚。`,
      { okText: "开始升级" },
    );
    if (!ok) return;
    setUpdatingAll(true);
    setBatchResult(null);
    try {
      const res = await apiReq<MarketUpdateAllResponse>(
        "/admin/api/plugins/market/update",
        { method: "POST", body: JSON.stringify({ all: true }) },
        (data) => Array.isArray(data.results) && Array.isArray(data.source_errors),
      );
      setBatchResult(res);
      if (res.ok) {
        toast(res.updated ? `已升级 ${res.updated} 个插件` : `已检查 ${res.checked} 个插件，没有可用更新`, "success");
      }
      await Promise.all([loadInstalled(), loadMarket(true), refreshPluginNav()]);
    } catch (e: unknown) {
      toast(errorMessage(e, "批量升级失败"), "error");
    } finally {
      setUpdatingAll(false);
    }
  };

  const confirmRemove = async () => {
    if (!removeTarget) return;
    setRemoving(true);
    try {
      const res = await apiReq<MarketActionResponse>(
        `/admin/api/plugins/${encodeURIComponent(removeTarget.name)}/remove`,
        {
          method: "POST",
          body: JSON.stringify({ purge_config: purgeConfig }),
        },
        (data) => data.plugin_removed === true,
      );
      toast(
        res.message ||
          (res.ok === false
            ? `已删除：${removeTarget.name}，但配置清理失败`
            : `已删除：${removeTarget.name}`),
        "warning",
      );
      setRemoveTarget(null);
      setPurgeConfig(false);
      await Promise.all([loadInstalled(), loadMarket(false), refreshPluginNav()]);
    } catch (e: unknown) {
      toast(errorMessage(e, "删除插件失败"), "error");
    } finally {
      setRemoving(false);
    }
  };

  const closeEditor = useCallback(() => {
    editorSeqRef.current += 1;
    setEditName(null);
    setEditSchema(null);
    setEditObj({});
    setRawJson("{}");
    setEditLoading(false);
    setEditLoaded(false);
    setEditLoadError("");
    setEditSaving(false);
  }, []);

  const openEditor = async (name: string) => {
    const seq = ++editorSeqRef.current;
    setEditName(name);
    setEditSchema(null);
    setEditObj({});
    setRawJson("");
    setEditLoading(true);
    setEditLoaded(false);
    setEditLoadError("");
    setEditSaving(false);
    try {
      const data = await apiReq<PluginConfigResponse>(`/admin/api/plugins/${encodeURIComponent(name)}/config`);
      if (seq !== editorSeqRef.current) return;
      const schemaData = data.schema || null;
      const defaults: Record<string, unknown> = {};
      const normProps = normalizeSchemaProperties(schemaData);
      if (normProps) {
        for (const [key, meta] of Object.entries(normProps)) {
          if (meta.default !== undefined) defaults[key] = meta.default;
        }
      }
      const cfg = { ...defaults, ...(data.config || {}) };
      setEditSchema(schemaData);
      setEditObj(cfg);
      setRawJson(JSON.stringify(cfg, null, 2));
      setEditLoaded(true);
      setEditLoadError("");
    } catch (e: unknown) {
      if (seq !== editorSeqRef.current) return;
      const msg = errorMessage(e, "读取插件配置失败");
      setEditLoaded(false);
      setEditLoadError(msg);
      toast(`读取失败：${msg}`, "error");
    } finally {
      if (seq === editorSeqRef.current) {
        setEditLoading(false);
      }
    }
  };

  const saveEditor = async () => {
    if (!editName || !editLoaded || editLoading || !!editLoadError || editSaving) return;
    const targetName = editName;
    const targetSeq = editorSeqRef.current;
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(rawJson);
    } catch (e: unknown) {
      toast(`JSON 格式无效：${errorMessage(e)}`, "error");
      return;
    }
    setEditSaving(true);
    try {
      const res = await apiReq<PluginConfigSaveResponse>(`/admin/api/plugins/${encodeURIComponent(targetName)}/config`, {
        method: "POST",
        body: JSON.stringify({ config: parsed }),
      });
      toast(res.reload ? `已保存 (${res.reload})` : "插件配置已保存", "success");
      if (targetSeq === editorSeqRef.current) {
        closeEditor();
      }
    } catch (e: unknown) {
      toast(`保存失败：${errorMessage(e)}`, "error");
    } finally {
      if (targetSeq === editorSeqRef.current) {
        setEditSaving(false);
      }
    }
  };

  const openSettings = async () => {
    setSettingsOpen(true);
    try {
      const res = await apiReq<MarketSettingsResponse>("/admin/api/plugins/market/settings");
      if (res.settings) {
        setMarketSettings(res.settings);
      }
    } catch (e: unknown) {
      toast(errorMessage(e, "读取市场配置失败"), "error");
    }
  };

  const saveSettings = async () => {
    if (!marketSettings) return;
    setSettingsSaving(true);
    try {
      const locked = marketSettings.env_locked || {};
      const payload: Record<string, unknown> = {
        cache_ttl_seconds: Number(marketSettings.cache_ttl_seconds) || 0,
        sources: marketSettings.sources,
      };
      if (!locked.plugins_dir) payload.plugins_dir = marketSettings.plugins_dir;
      if (!locked.proxy) payload.proxy = marketSettings.proxy;
      if (!locked.github_mirror) payload.github_mirror = marketSettings.github_mirror;

      const res = await apiReq<MarketSettingsResponse>("/admin/api/plugins/market/settings", {
        method: "POST",
        body: JSON.stringify({ settings: payload }),
      });
      if (res.settings) setMarketSettings(res.settings);
      toast(res.message || "插件市场配置已保存", res.restart_required ? "warning" : "success");
      setSettingsOpen(false);
      await Promise.all([loadInstalled(), loadMarket(true)]);
    } catch (e: unknown) {
      toast(errorMessage(e, "保存市场配置失败"), "error");
    } finally {
      setSettingsSaving(false);
    }
  };

  const installedByName = useMemo(() => {
    const map = new Map<string, InstalledPluginItem>();
    for (const item of installed) map.set(item.name, item);
    return map;
  }, [installed]);

  const unloadedNames = useMemo(() => {
    const loadedSet = new Set(loaded.map((p) => p.name));
    return [...new Set([...available, ...desired.filter((name) => !loadedSet.has(name))])];
  }, [available, desired, loaded]);

  const refreshAll = async () => {
    await Promise.all([loadInstalled(), loadMarket(tab === "market")]);
  };

  return (
    <div className="ed-chapter">
      <div className="ed-chapter-bar">
        <div className="ed-chapter-bar__left" style={{ display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <h2 className="ed-chapter-bar__title">插件</h2>
          <div className="ed-chapter-tabs" role="tablist">
            {(
              [
                { key: "installed", label: `已安装 (${installedSummary.total})` },
                {
                  key: "market",
                  label: updatableCount > 0 ? `插件市场 · ${updatableCount} 可更新` : "插件市场",
                },
              ] as const
            ).map((item) => {
              const active = tab === item.key;
              return (
                <button
                  key={item.key}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`ed-chapter-tab${active ? " is-active" : ""}`}
                  onClick={() => setTab(item.key)}
                >
                  {active && (
                    <motion.span
                      layoutId="plugins-tab-bar"
                      className="ed-chapter-tab__bar"
                      transition={{ type: "spring", stiffness: 460, damping: 34 }}
                    />
                  )}
                  <span>{item.label}</span>
                </button>
              );
            })}
          </div>
        </div>
        <div className="ed-chapter-bar__actions">
          {updatableCount > 0 && (
            <EdButton size="sm" variant="primary" disabled={updatingAll} onClick={updateAll}>
              {updatingAll ? "升级中..." : `全部升级 (${updatableCount})`}
            </EdButton>
          )}
          <EdButton size="sm" variant="ghost" onClick={openSettings}>仓库源设置</EdButton>
          <EdButton size="sm" variant="ghost" onClick={refreshAll}>刷新</EdButton>
        </div>
      </div>

      {batchResult && !batchResult.ok && (
        <section className="ed-cell" role="status">
          <strong>上次批量升级</strong>
          <p>已检查 {batchResult.checked} 个插件，可更新 {batchResult.updatable}，已升级 {batchResult.updated}，失败 {batchResult.failed}</p>
          <ul>
            {batchResult.source_errors.map((source) => (
              <li key={source.source_id}>仓库 {source.source_id} 获取失败（{source.error}）</li>
            ))}
            {batchResult.results.filter((item) => !item.ok).map((item) => (
              <li key={`plugin-${item.plugin_id}`}>{item.plugin_id} · {item.message}</li>
            ))}
          </ul>
        </section>
      )}

      <div className="ed-grid ed-grid--3">
        <div className="ed-cell">
          <div className="ed-label"><span>运行中</span></div>
          <div className="ed-num-lg"><AnimatedNumber value={loaded.length} /></div>
        </div>
        <div className="ed-cell">
          <div className="ed-label"><span>已安装</span></div>
          <div style={{ display: "flex", alignItems: "baseline", gap: 10 }}>
            <div className="ed-num-lg"><AnimatedNumber value={installedSummary.total} /></div>
            <span style={{ fontSize: 12, color: "var(--ink-faint)" }}>
              云端 {installedSummary.cloudCount} · 本地 {installedSummary.localCount}
            </span>
          </div>
        </div>
        <div
          className="ed-cell"
          style={{ cursor: updatableCount > 0 ? "pointer" : "default" }}
          onClick={() => {
            if (updatableCount > 0) {
              setTab("market");
              setMarketFilter("updatable");
            }
          }}
        >
          <div className="ed-label"><span>可更新</span></div>
          <div style={{ display: "flex", alignItems: "baseline", gap: 10 }}>
            <div className="ed-num-lg"><AnimatedNumber value={updatableCount} /></div>
            {pluginsDir && (
              <span
                style={{
                  fontFamily: "var(--font-mono)",
                  fontSize: 11,
                  color: "var(--ink-faint)",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
                title={pluginsDir}
              >
                {pluginsDir}
              </span>
            )}
          </div>
        </div>
      </div>

      {tab === "installed" ? (
        <>
          <section className="ed-cell ed-cell--flush">
            <div className="ed-cell-head" style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <div className="ed-label"><span>运行中插件</span></div>
              {installedSummary.total === 0 && !initialLoading && (
                <EdButton size="sm" variant="primary" onClick={() => setTab("market")}>前往插件市场下载</EdButton>
              )}
            </div>
            {initialLoading ? (
              <TableSkeleton rows={3} />
            ) : (
              <div className="ed-table-wrap">
                <table className="ed-table">
                  <thead>
                    <tr>
                      <th style={{ width: "16%" }}>名称</th>
                      <th style={{ width: "22%" }}>描述</th>
                      <th style={{ width: "11%" }}>版本</th>
                      <th style={{ width: "9%" }}>来源</th>
                      <th style={{ width: "8%" }}>自启</th>
                      <th style={{ width: "14%" }}>命令</th>
                      <th style={{ width: "20%" }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {loaded.length === 0 ? (
                      <tr>
                        <td colSpan={7} className="ed-empty">
                          暂无运行中的插件，可前往「插件市场」按需下载安装
                        </td>
                      </tr>
                    ) : (
                      loaded.map((p) => {
                        const disk = installedByName.get(p.name);
                        const marketItem = marketById.get(p.name);
                        const origin = disk?.origin || p.origin || "local";
                        const busyLabel = busyIds[p.name];
                        const cmds = [
                          ...(p.mention_prefixes || []),
                          ...(p.slash_commands || []).map((c) => (c.startsWith("/") ? c : `/${c}`)),
                        ];
                        return (
                          <tr key={p.name}>
                            <td>
                              <div style={{ fontFamily: "var(--font-mono)", color: "var(--ink)", fontWeight: 500 }}>
                                {p.name}
                              </div>
                              {disk?.has_admin_ui && (
                                <span className="ed-tag ed-tag--gold" style={{ marginTop: 4, display: "inline-block" }}>
                                  含后台页面
                                </span>
                              )}
                            </td>
                            <td>{p.description || "-"}</td>
                            <td style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
                              <div>{p.version || disk?.version || "-"}</div>
                              {marketItem?.update_available && (
                                <span className="ed-tag ed-tag--gold" style={{ marginTop: 4, display: "inline-block" }}>
                                  新 v{marketItem.version}
                                </span>
                              )}
                            </td>
                            <td>
                              <span className={`ed-tag ${origin === "market" ? "ed-tag--ok" : "ed-tag--muted"}`}>
                                {origin === "market" ? "云端" : "本地"}
                              </span>
                            </td>
                            <td>{desired.includes(p.name) ? "启用" : "停用"}</td>
                            <td>
                              <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                                {cmds.length ? cmds.slice(0, 4).map((c) => <span key={c} className="ed-tag">{c}</span>) : "—"}
                                {cmds.length > 4 && <span className="ed-tag ed-tag--muted">+{cmds.length - 4}</span>}
                              </div>
                            </td>
                            <td>
                              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                                {marketItem?.update_available && origin === "market" && (
                                  <EdButton
                                    size="sm"
                                    variant="primary"
                                    disabled={!!busyLabel}
                                    onClick={() => updateOne(p.name)}
                                  >
                                    {busyLabel === "升级中" ? "升级中" : "升级"}
                                  </EdButton>
                                )}
                                {!p.builtin && !desired.includes(p.name) && (
                                  <EdButton size="sm" disabled={!!busyLabel} onClick={() => loadOne(p.name)}>
                                    启用自启
                                  </EdButton>
                                )}
                                <EdButton size="sm" variant="default" disabled={!!busyLabel} onClick={() => openEditor(p.name)}>
                                  配置
                                </EdButton>
                                <EdButton size="sm" variant="ghost" disabled={!!busyLabel} onClick={() => reloadOne(p.name)}>
                                  重载
                                </EdButton>
                                {!p.builtin && (
                                  <EdButton size="sm" variant="ghost" disabled={!!busyLabel} onClick={() => unloadOne(p.name)}>
                                    停用
                                  </EdButton>
                                )}
                                {!p.builtin && (
                                  <EdButton
                                    size="sm"
                                    variant="danger"
                                    disabled={!!busyLabel}
                                    onClick={() => {
                                      setPurgeConfig(false);
                                      setRemoveTarget({ name: p.name, origin });
                                    }}
                                  >
                                    删除
                                  </EdButton>
                                )}
                              </div>
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {unloadedNames.length > 0 && (
            <section className="ed-cell ed-cell--flush">
              <div className="ed-cell-head">
                <div className="ed-label"><span>已安装未运行</span></div>
              </div>
              <div className="ed-table-wrap">
                <table className="ed-table">
                  <thead>
                    <tr>
                      <th style={{ width: "18%" }}>插件名称</th>
                      <th style={{ width: "12%" }}>版本</th>
                      <th style={{ width: "10%" }}>来源</th>
                      <th style={{ width: "10%" }}>下次启动</th>
                      <th style={{ width: "22%" }}>状态提示</th>
                      <th style={{ width: "28%" }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {unloadedNames.map((name) => {
                      const disk = installedByName.get(name);
                      const marketItem = marketById.get(name);
                      const origin = disk?.origin || "local";
                      const busyLabel = busyIds[name];
                      const onDisk = available.includes(name);
                      return (
                        <tr key={name}>
                          <td style={{ fontFamily: "var(--font-mono)", color: "var(--ink)", fontWeight: 500 }}>{name}</td>
                          <td style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
                            {disk?.version || "-"}
                            {marketItem?.update_available && origin === "market" && (
                              <span className="ed-tag ed-tag--gold" style={{ marginLeft: 6 }}>新 v{marketItem.version}</span>
                            )}
                          </td>
                          <td>
                            <span className={`ed-tag ${origin === "market" ? "ed-tag--ok" : "ed-tag--muted"}`}>
                              {onDisk ? (origin === "market" ? "云端" : "本地") : "缺失"}
                            </span>
                          </td>
                          <td>{desired.includes(name) ? "启用" : "停用"}</td>
                          <td style={{ fontSize: 12, color: disk?.compatibility_error ? "#ff6961" : "var(--ink-faint)" }}>
                            {disk?.compatibility_error || (onDisk ? "已停用" : "目录不存在")}
                          </td>
                          <td>
                            <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                              {onDisk && (
                                <EdButton
                                  size="sm"
                                  variant="primary"
                                  disabled={!!busyLabel || disk?.compatible === false}
                                  onClick={() => loadOne(name)}
                                >
                                  {busyLabel === "启用中" ? "启用中" : "启用"}
                                </EdButton>
                              )}
                              {onDisk && (
                                <EdButton size="sm" variant="default" disabled={!!busyLabel} onClick={() => openEditor(name)}>
                                  配置
                                </EdButton>
                              )}
                              {onDisk && marketItem?.update_available && origin === "market" && (
                                <EdButton
                                  size="sm"
                                  variant="ghost"
                                  disabled={!!busyLabel}
                                  onClick={() => updateOne(name)}
                                >
                                  升级
                                </EdButton>
                              )}
                              {desired.includes(name) && (
                                <EdButton size="sm" variant="ghost" disabled={!!busyLabel} onClick={() => unloadOne(name, "取消自启")}>
                                  取消自启
                                </EdButton>
                              )}
                              {onDisk && (
                                <EdButton
                                  size="sm"
                                  variant="danger"
                                  disabled={!!busyLabel}
                                  onClick={() => {
                                    setPurgeConfig(false);
                                    setRemoveTarget({ name, origin });
                                  }}
                                >
                                  删除
                                </EdButton>
                              )}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </>
      ) : (
        <>
          <section className="ed-cell" style={{ display: "grid", gap: 14 }}>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center" }}>
              <input
                className="ed-input"
                style={{ flex: "1 1 240px" }}
                placeholder="搜索插件名称、功能描述、标签或指令..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
              <div style={{ minWidth: 160 }}>
                <EditorialSelect
                  value={sourceFilter}
                  onChange={setSourceFilter}
                  options={[
                    { value: "", label: "全部仓库源" },
                    ...marketSources.map((src) => ({ value: src.id, label: src.name || src.id })),
                  ]}
                />
              </div>
              <div style={{ minWidth: 140 }}>
                <EditorialSelect
                  value={marketFilter}
                  onChange={(v) => setMarketFilter(v as MarketFilter)}
                  options={[
                    { value: "all", label: "全部状态" },
                    { value: "uninstalled", label: "仅未安装" },
                    { value: "updatable", label: `可更新 (${updatableCount})` },
                  ]}
                />
              </div>
              <EdButton size="sm" variant="ghost" disabled={marketLoading} onClick={() => loadMarket(true)}>
                {marketLoading ? "同步中..." : "强制拉取"}
              </EdButton>
            </div>

            {sourceErrors.length > 0 && (
              <div
                style={{
                  padding: "12px 14px",
                  borderRadius: 12,
                  background: "rgba(255, 159, 10, 0.09)",
                  border: "1px solid rgba(255, 159, 10, 0.28)",
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: 12,
                  flexWrap: "wrap",
                }}
              >
                <div style={{ fontSize: 12.5, color: "var(--ink)" }}>
                  <strong>仓库源拉取失败　</strong>
                  {sourceErrors.map((e) => `${e.source_name || e.source_id} (${e.error})`).join(" · ")}
                </div>
                <EdButton size="sm" variant="ghost" onClick={openSettings}>
                  配置代理 / 镜像加速
                </EdButton>
              </div>
            )}
          </section>

          {(marketLoading && !marketLoadedOnce) || (sourceFilter && sourceCatalog?.id !== sourceFilter) ? (
            <MarketGridSkeleton />
          ) : filteredMarket.length === 0 ? (
            <section className="ed-cell">
              <div className="ed-empty">
                {!sourceFilter && marketPlugins.length === 0
                  ? "当前未能从云端仓库获取到插件列表，请检查仓库源地址或配置代理/加速镜像"
                  : "没有符合筛选条件的插件"}
              </div>
            </section>
          ) : (
            <div className="ed-grid ed-grid--2">
              {filteredMarket.map((item) => {
                const busyLabel = busyIds[item.id];
                const isLocalConflict = item.installed && item.install_origin === "local";
                const fromOtherSource = item.install_origin === "market" && item.installed_source_id !== item.source_id;
                const canManage = item.installed && !fromOtherSource;
                return (
                  <article
                    key={`${item.source_id}:${item.id}`}
                    className="ed-cell"
                    style={{ display: "grid", gap: 12, alignContent: "space-between" }}
                  >
                    <div style={{ display: "grid", gap: 8 }}>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 10 }}>
                        <div>
                          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                            <strong style={{ fontSize: 15.5, color: "var(--ink)" }}>{item.name || item.id}</strong>
                            <span style={{ fontFamily: "var(--font-mono)", fontSize: 12, color: "var(--ink-faint)" }}>
                              {item.id}
                            </span>
                          </div>
                          <div style={{ fontSize: 12, color: "var(--ink-faint)", marginTop: 2 }}>
                            {item.source_name}
                            {item.author ? ` · ${item.author}` : ""}
                            {item.size ? ` · ${formatBytes(item.size)}` : ""}
                          </div>
                        </div>
                        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", justifyContent: "flex-end" }}>
                          <span className="ed-tag" style={{ fontFamily: "var(--font-mono)" }}>v{item.version}</span>
                          {item.has_admin_ui && <span className="ed-tag ed-tag--gold">后台页</span>}
                          {item.update_available && <span className="ed-tag ed-tag--gold">可更新</span>}
                          {item.installed && !item.update_available && (
                            <span className={`ed-tag ${isLocalConflict ? "ed-tag--muted" : "ed-tag--ok"}`}>
                              {fromOtherSource ? `安装源 ${item.installed_source_id}` : isLocalConflict ? "本地同名" : item.loaded ? "运行中" : "已安装"}
                            </span>
                          )}
                        </div>
                      </div>

                      <div style={{ fontSize: 13, color: "var(--ink-soft)", lineHeight: 1.55 }}>
                        {item.description || "暂无简介"}
                      </div>

                      {((item.tags && item.tags.length > 0) || (item.commands && item.commands.length > 0)) && (
                        <div style={{ display: "flex", flexWrap: "wrap", gap: 5 }}>
                          {(item.tags || []).map((tag) => (
                            <span key={tag} className="ed-tag ed-tag--muted">#{tag}</span>
                          ))}
                          {(item.commands || []).slice(0, 4).map((cmd) => (
                            <span key={cmd} className="ed-tag" style={{ fontFamily: "var(--font-mono)" }}>{cmd}</span>
                          ))}
                        </div>
                      )}

                      {!item.compatible && (
                        <div style={{ fontSize: 12, color: "#ff6961" }}>
                          不兼容：{item.compatibility_error || "环境不满足要求"}
                        </div>
                      )}
                    </div>

                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, paddingTop: 6, borderTop: "1px solid var(--rule)" }}>
                      <span style={{ fontFamily: "var(--font-mono)", fontSize: 11, color: "var(--ink-faint)" }}>
                        {item.installed_version ? `当前 v${item.installed_version}` : `SHA256 ${item.sha256.slice(0, 8)}`}
                      </span>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                        {!item.installed && (
                          <EdButton
                            size="sm"
                            variant="primary"
                            disabled={!item.compatible || !!busyLabel}
                            onClick={() => installFromMarket(item)}
                          >
                            {busyLabel || "安装"}
                          </EdButton>
                        )}
                        {item.update_available && !isLocalConflict && (
                          <EdButton
                            size="sm"
                            variant="primary"
                            disabled={!item.compatible || !!busyLabel}
                            onClick={() => updateOne(item.id)}
                          >
                            {busyLabel || `升级到 v${item.version}`}
                          </EdButton>
                        )}
                        {canManage && (
                          <EdButton size="sm" variant="default" disabled={!!busyLabel} onClick={() => openEditor(item.id)}>
                            配置
                          </EdButton>
                        )}
                        {canManage && !item.loaded && (
                          <EdButton size="sm" variant="ghost" disabled={!!busyLabel} onClick={() => loadOne(item.id)}>
                            启用
                          </EdButton>
                        )}
                        {canManage && !isLocalConflict && (
                          <EdButton
                            size="sm"
                            variant="danger"
                            disabled={!!busyLabel}
                            onClick={() => {
                              setPurgeConfig(false);
                              setRemoveTarget({ name: item.id, origin: "market" });
                            }}
                          >
                            删除
                          </EdButton>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </>
      )}

      {/* 插件配置抽屉 */}
      <SlideSheet
        open={!!editName}
        wide
        title={`配置 · ${editName || ""}`}
        onClose={closeEditor}
        footer={
          <>
            <EdButton variant="ghost" onClick={closeEditor}>取消</EdButton>
            <EdButton
              variant="primary"
              disabled={!editLoaded || editLoading || !!editLoadError || editSaving}
              onClick={saveEditor}
            >
              {editSaving ? "保存中..." : "保存并重载"}
            </EdButton>
          </>
        }
      >
        {editLoading ? (
          <TableSkeleton rows={4} />
        ) : editLoadError ? (
          <div
            style={{
              border: "1px solid var(--crimson, #c53030)",
              borderRadius: 12,
              padding: "14px 16px",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
            }}
          >
            <div style={{ fontSize: 13, color: "var(--ink)" }}>
              读取插件配置失败，已锁定保存以防清空原配置：{editLoadError}
            </div>
            <EdButton size="sm" variant="ghost" onClick={() => { if (editName) void openEditor(editName); }}>
              重试读取
            </EdButton>
          </div>
        ) : (
          <>
            {normalizeSchemaProperties(editSchema) && (
              <div style={{ marginBottom: 20 }}>
                <SchemaFields
                  schema={editSchema!}
                  value={editObj}
                  onChange={(next) => {
                    setEditObj(next);
                    setRawJson(JSON.stringify(next, null, 2));
                  }}
                />
              </div>
            )}
            <details open={!normalizeSchemaProperties(editSchema)} style={{ border: "1px solid var(--rule)", borderRadius: 14, padding: 14 }}>
              <summary style={{ cursor: "pointer", fontSize: 12.5, fontWeight: 500, color: "var(--ink-soft)" }}>
                原始 JSON
              </summary>
              <textarea
                className="ed-textarea ed-input--mono"
                style={{ marginTop: 12, minHeight: 240 }}
                spellCheck={false}
                value={rawJson}
                onChange={(e) => {
                  setRawJson(e.target.value);
                  try {
                    const parsed = JSON.parse(e.target.value);
                    if (parsed && typeof parsed === "object") setEditObj(parsed);
                  } catch {
                    // editing in progress
                  }
                }}
              />
            </details>
          </>
        )}
      </SlideSheet>

      {/* 删除插件确认抽屉 */}
      <SlideSheet
        open={!!removeTarget}
        title={`删除插件 · ${removeTarget?.name || ""}`}
        onClose={() => !removing && setRemoveTarget(null)}
        footer={
          <>
            <EdButton variant="ghost" disabled={removing} onClick={() => setRemoveTarget(null)}>取消</EdButton>
            <EdButton variant="danger" disabled={removing} onClick={confirmRemove}>
              {removing ? "删除中..." : "确认删除"}
            </EdButton>
          </>
        }
      >
        <div style={{ display: "grid", gap: 16 }}>
          <div style={{ fontSize: 13.5, color: "var(--ink-soft)", lineHeight: 1.6 }}>
            将先停止运行并移除磁盘上的插件目录 <code style={{ fontFamily: "var(--font-mono)" }}>{removeTarget?.name}</code>。
            {removeTarget?.origin === "local" && "（注意：该插件为手动放置的本地插件，删除后无法从云端直接还原）"}
          </div>
          <div className="ed-switch-row">
            <div>
              <div className="ed-field__label">同时清理配置文件</div>
              <div style={{ fontSize: 11.5, color: "var(--ink-faint)" }}>
                默认保留 config/plugins/{removeTarget?.name}/config.json，重装时无需重新填写
              </div>
            </div>
            <ToggleSwitch checked={purgeConfig} onChange={setPurgeConfig} />
          </div>
        </div>
      </SlideSheet>

      {/* 仓库源与网络设置抽屉 */}
      <SlideSheet
        open={settingsOpen}
        wide
        title="云端仓库源与网络设置"
        onClose={() => !settingsSaving && setSettingsOpen(false)}
        footer={
          <>
            <EdButton variant="ghost" disabled={settingsSaving} onClick={() => setSettingsOpen(false)}>取消</EdButton>
            <EdButton variant="primary" disabled={settingsSaving || !marketSettings} onClick={saveSettings}>
              {settingsSaving ? "保存中..." : "保存设置"}
            </EdButton>
          </>
        }
      >
        {!marketSettings ? (
          <TableSkeleton rows={4} />
        ) : (
          <div style={{ display: "grid", gap: 18 }}>
            <div className="ed-form-grid">
              <div className="ed-field ed-field--wide">
                <label className="ed-field__label">
                  插件存放目录
                  {marketSettings.env_locked?.plugins_dir && (
                    <span className="ed-tag ed-tag--gold" style={{ marginLeft: 8 }}>
                      已由 {marketSettings.env_locked.plugins_dir} 锁定
                    </span>
                  )}
                </label>
                <input
                  className="ed-input ed-input--mono"
                  disabled={!!marketSettings.env_locked?.plugins_dir}
                  value={marketSettings.plugins_dir}
                  onChange={(e) => setMarketSettings({ ...marketSettings, plugins_dir: e.target.value })}
                  placeholder="data/plugins"
                />
                {(marketSettings.active_plugins_dir || marketSettings.resolved_plugins_dir) && (
                  <div style={{ fontSize: 11.5, color: "var(--ink-faint)", marginTop: 4, display: "grid", gap: 2 }}>
                    <div>当前生效路径：{marketSettings.active_plugins_dir || marketSettings.resolved_plugins_dir}</div>
                    {marketSettings.saved_plugins_dir && (
                      <div
                        style={{
                          color: marketSettings.plugins_dir_restart_required ? "var(--gold)" : "var(--ink-faint)",
                        }}
                      >
                        已保存路径：{marketSettings.saved_plugins_dir}
                        {marketSettings.plugins_dir_restart_required ? "（重启后生效）" : ""}
                      </div>
                    )}
                  </div>
                )}
              </div>

              <div className="ed-field">
                <label className="ed-field__label">
                  市场专用代理
                  {marketSettings.env_locked?.proxy && (
                    <span className="ed-tag ed-tag--gold" style={{ marginLeft: 8 }}>
                      {marketSettings.env_locked.proxy}
                    </span>
                  )}
                </label>
                <input
                  className="ed-input ed-input--mono"
                  disabled={!!marketSettings.env_locked?.proxy}
                  value={marketSettings.proxy}
                  onChange={(e) => setMarketSettings({ ...marketSettings, proxy: e.target.value })}
                  placeholder="留空继承 oopz.proxy（如 http://127.0.0.1:7890）"
                />
                <div style={{ fontSize: 11.5, color: "var(--ink-faint)", marginTop: 4 }}>
                  当前生效：{marketSettings.effective_proxy || "跟随系统"}
                </div>
              </div>

              <div className="ed-field">
                <label className="ed-field__label">
                  GitHub 加速镜像前缀
                  {marketSettings.env_locked?.github_mirror && (
                    <span className="ed-tag ed-tag--gold" style={{ marginLeft: 8 }}>
                      {marketSettings.env_locked.github_mirror}
                    </span>
                  )}
                </label>
                <input
                  className="ed-input ed-input--mono"
                  disabled={!!marketSettings.env_locked?.github_mirror}
                  value={marketSettings.github_mirror}
                  onChange={(e) => setMarketSettings({ ...marketSettings, github_mirror: e.target.value })}
                  placeholder="可选，如 https://gh-proxy.com/"
                />
              </div>

              <div className="ed-field">
                <label className="ed-field__label">索引缓存时间（秒）</label>
                <input
                  className="ed-input"
                  type="number"
                  min={0}
                  max={86400}
                  value={marketSettings.cache_ttl_seconds}
                  onChange={(e) =>
                    setMarketSettings({ ...marketSettings, cache_ttl_seconds: Number(e.target.value) || 0 })
                  }
                />
              </div>
            </div>

            <div style={{ display: "grid", gap: 12 }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <div className="ed-label"><span>仓库源列表（registry.json）</span></div>
                <EdButton
                  size="sm"
                  variant="ghost"
                  onClick={() =>
                    setMarketSettings({
                      ...marketSettings,
                      sources: [
                        ...marketSettings.sources,
                        {
                          id: `custom_${marketSettings.sources.length + 1}`,
                          name: "自定义插件源",
                          url: "https://",
                          enabled: true,
                        },
                      ],
                    })
                  }
                >
                  + 添加源
                </EdButton>
              </div>

              {marketSettings.sources.map((src, idx) => (
                <div
                  key={idx}
                  style={{
                    border: "1px solid var(--rule)",
                    borderRadius: 12,
                    padding: 14,
                    display: "grid",
                    gap: 10,
                  }}
                >
                  <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
                    <input
                      className="ed-input ed-input--mono"
                      style={{ flex: "0 1 150px" }}
                      placeholder="源 ID"
                      value={src.id}
                      onChange={(e) => {
                        const next = [...marketSettings.sources];
                        next[idx] = { ...src, id: e.target.value };
                        setMarketSettings({ ...marketSettings, sources: next });
                      }}
                    />
                    <input
                      className="ed-input"
                      style={{ flex: "1 1 180px" }}
                      placeholder="显示名称"
                      value={src.name}
                      onChange={(e) => {
                        const next = [...marketSettings.sources];
                        next[idx] = { ...src, name: e.target.value };
                        setMarketSettings({ ...marketSettings, sources: next });
                      }}
                    />
                    <ToggleSwitch
                      checked={src.enabled}
                      onChange={(v) => {
                        const next = [...marketSettings.sources];
                        next[idx] = { ...src, enabled: v };
                        setMarketSettings({ ...marketSettings, sources: next });
                      }}
                    />
                    <EdButton
                      size="sm"
                      variant="danger"
                      onClick={() =>
                        setMarketSettings({
                          ...marketSettings,
                          sources: marketSettings.sources.filter((_, i) => i !== idx),
                        })
                      }
                    >
                      移除
                    </EdButton>
                  </div>
                  <input
                    className="ed-input ed-input--mono"
                    placeholder="https://.../registry.json"
                    value={src.url}
                    onChange={(e) => {
                      const next = [...marketSettings.sources];
                      next[idx] = { ...src, url: e.target.value };
                      setMarketSettings({ ...marketSettings, sources: next });
                    }}
                  />
                </div>
              ))}
            </div>
          </div>
        )}
      </SlideSheet>
    </div>
  );
}
