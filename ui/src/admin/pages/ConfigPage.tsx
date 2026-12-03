import React, { useCallback, useEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { EdButton } from "../components/EditorialPrimitives";
import { apiReq, getAdminBase } from "../lib/api";
import { useApp } from "../lib/context";
import {
  errorMessage,
  type AdminConfigResponse,
  type ConfigSaveResponse,
  type ConfigSchemaMap,
  type ConfigValuesMap,
  type ConfiguredSecrets,
  type GameIcon,
  type OopzLoginResponse,
  type PlatformAccountResponse,
  type PlayingStateIconProbeResponse,
  type PlayingStateSnapshot,
  type ProxyFormState,
  type QrCheckResponse,
  type QrStartResponse,
  type QrState,
  type WebListenStatus,
} from "../lib/types";
import { BasicConfigTab } from "./config/BasicConfigTab";
import { BotConfigTab } from "./config/BotConfigTab";
import { parseProxy } from "./config/ConfigFields";
import { MusicPlatformTab } from "./config/MusicPlatformTab";

type TabKey = "basic" | "bot" | "music" | "schedule";

const TABS: { key: TabKey; num: string; label: string }[] = [
  { key: "basic", num: "01", label: "基础设置" },
  { key: "bot", num: "02", label: "机器人" },
  { key: "music", num: "03", label: "音乐与平台" },
  { key: "schedule", num: "04", label: "通知" },
];

const INITIAL_QR: QrState = {
  img: "",
  link: "",
  status: "未开始",
  account: "未检测",
  accountOk: false,
  canSave: false,
  busy: false,
};

const INITIAL_SECRETS: ConfiguredSecrets = {
  admin_password: false,
  oopz_password: false,
  redis_password: false,
  netease_cookie: false,
  qq_cookie: false,
  bili_cookie: false,
};

export function ConfigPage() {
  const { setStatus, toast, confirm } = useApp();

  const [tab, setTab] = useState<TabKey>("basic");
  const [schema, setSchema] = useState<ConfigSchemaMap>({});
  const [vals, setVals] = useState<ConfigValuesMap>({});
  const [configured, setConfigured] = useState<ConfiguredSecrets>(INITIAL_SECRETS);
  const [proxy, setProxy] = useState<ProxyFormState>({ mode: "direct", scheme: "http", host: "127.0.0.1", port: "7890" });
  const [areaHint, setAreaHint] = useState("");
  const [webListen, setWebListen] = useState<WebListenStatus | null>(null);
  const [playingState, setPlayingState] = useState<PlayingStateSnapshot | null>(null);
  const gameIcons = playingState?.game_icons ?? [];
  const [iconPreview, setIconPreview] = useState<(GameIcon & { found: boolean }) | null>(null);
  const [iconProbing, setIconProbing] = useState(false);
  const [iconPickerOpen, setIconPickerOpen] = useState(false);
  const [oopzPwd, setOopzPwd] = useState("");
  const [oopzStatus, setOopzStatus] = useState("");

  const [neteaseQr, setNeteaseQr] = useState<QrState>(INITIAL_QR);
  const [biliQr, setBiliQr] = useState<QrState>(INITIAL_QR);

  const neteaseTimer = useRef<number | null>(null);
  const biliTimer = useRef<number | null>(null);

  const stopQrTimers = useCallback(() => {
    if (neteaseTimer.current) { window.clearInterval(neteaseTimer.current); neteaseTimer.current = null; }
    if (biliTimer.current) { window.clearInterval(biliTimer.current); biliTimer.current = null; }
  }, []);

  useEffect(() => stopQrTimers, [stopQrTimers]);

  const setField = (path: string, value: string | number | boolean) => {
    setVals((prev) => ({ ...prev, [path]: value }));
  };

  const checkAccount = useCallback(async (platform: "netease" | "bilibili", isConfigured: boolean) => {
    const setter = platform === "netease" ? setNeteaseQr : setBiliQr;
    if (!isConfigured) {
      setter((s) => ({ ...s, account: "未登录", accountOk: false }));
      return;
    }
    setter((s) => ({ ...s, account: "检测中...", accountOk: false }));
    try {
      const data = await apiReq<PlatformAccountResponse>(`/admin/api/${platform}/account`);
      if (data.logged_in && data.profile?.user_id) {
        setter((s) => ({
          ...s,
          account: `${data.profile?.nickname || "未命名账号"} (ID: ${data.profile?.user_id})`,
          accountOk: true,
        }));
      } else {
        setter((s) => ({ ...s, account: data.message || "未登录或已过期", accountOk: false }));
      }
    } catch (e: unknown) {
      setter((s) => ({ ...s, account: errorMessage(e, "检测失败"), accountOk: false }));
    }
  }, []);

  const loadConfig = useCallback(async () => {
    try {
      const data = await apiReq<AdminConfigResponse>("/admin/api/config");
      const cfg = data.config || {};
      const sc = data.schema || {};
      setSchema(sc);

      const get = (path: string, nullish = false): string | number | boolean => {
        const [g, k] = path.split(".");
        const raw = cfg[g]?.[k];
        const def = sc[g]?.[k]?.default ?? "";
        if (sc[g]?.[k]?.type === "bool") return !!raw;
        const picked = nullish ? (raw ?? def) : (raw || def);
        if (typeof picked === "boolean" || typeof picked === "number" || typeof picked === "string") {
          return picked;
        }
        return "";
      };

      const next: ConfigValuesMap = {
        "web_player.url": get("web_player.url"),
        "web_player.host": get("web_player.host"),
        "web_player.port": get("web_player.port"),
        "web_player.token_ttl_seconds": get("web_player.token_ttl_seconds", true),
        "web_player.cookie_max_age_seconds": get("web_player.cookie_max_age_seconds", true),
        "web_player.link_idle_release_seconds": get("web_player.link_idle_release_seconds", true),
        "web_player.send_link_enabled": get("web_player.send_link_enabled"),
        "web_player.cookie_secure": get("web_player.cookie_secure"),
        "web_player.admin_path": get("web_player.admin_path"),
        "web_player.admin_session_ttl_seconds": get("web_player.admin_session_ttl_seconds", true),
        "web_player.admin_cookie_secure": get("web_player.admin_cookie_secure"),
        "web_player.admin_password": "",

        "redis.host": get("redis.host"),
        "redis.port": get("redis.port"),
        "redis.db": get("redis.db"),
        "redis.decode_responses": get("redis.decode_responses"),
        "redis.password": "",

        "auto_recall.enabled": get("auto_recall.enabled"),
        "auto_recall.delay": get("auto_recall.delay"),
        "area_join_notify.enabled": get("area_join_notify.enabled"),
        "area_join_notify.poll_interval_seconds": get("area_join_notify.poll_interval_seconds"),
        "area_join_notify.auto_assign_role_id": get("area_join_notify.auto_assign_role_id"),
        "area_join_notify.auto_assign_role_name": get("area_join_notify.auto_assign_role_name"),
        "area_join_notify.message_template": get("area_join_notify.message_template"),
        "area_join_notify.message_template_leave": get("area_join_notify.message_template_leave"),
        "playing_state.enabled": get("playing_state.enabled"),
        "playing_state.sync_music": get("playing_state.sync_music"),
        "playing_state.default_display": get("playing_state.default_display"),
        "playing_state.default_text": get("playing_state.default_text"),
        "playing_state.default_game_id": get("playing_state.default_game_id", true),
        "playing_state.default_music_app": get("playing_state.default_music_app") || "网易云音乐",
        "command_cooldown.enabled": get("command_cooldown.enabled"),
        "command_cooldown.default_seconds": get("command_cooldown.default_seconds", true),
        "command_cooldown.exempt_admins": get("command_cooldown.exempt_admins"),

        "oopz.default_area": get("oopz.default_area"),
        "oopz.default_channel": get("oopz.default_channel"),
        "oopz.use_announcement_style": get("oopz.use_announcement_style"),
        "oopz.login_phone": get("oopz.login_phone"),
        "oopz.agora_app_id": get("oopz.agora_app_id"),
        "oopz.agora_init_timeout": get("oopz.agora_init_timeout"),

        "netease.base_url": get("netease.base_url"),
        "netease.audio_download_timeout": get("netease.audio_download_timeout"),
        "netease.audio_download_retries": get("netease.audio_download_retries"),
        "netease.audio_quality": get("netease.audio_quality"),
        "netease.cookie": cfg.netease?.cookie || "",

        "music.auto_play_enabled": get("music.auto_play_enabled"),
        "music.default_volume": get("music.default_volume", true),

        "qq_music.enabled": get("qq_music.enabled"),
        "qq_music.base_url": get("qq_music.base_url"),
        "qq_music.cookie": cfg.qq_music?.cookie || "",

        "bilibili_music.enabled": get("bilibili_music.enabled"),
        "bilibili_music.cookie": cfg.bilibili_music?.cookie || "",
      };

      setVals(next);
      setProxy(parseProxy(cfg.oopz?.proxy));
      setConfigured({
        admin_password: !!cfg.web_player?.admin_password_configured,
        oopz_password: !!cfg.oopz?.login_password_configured,
        redis_password: !!cfg.redis?.password_configured,
        netease_cookie: !!cfg.netease?.cookie_configured,
        qq_cookie: !!cfg.qq_music?.cookie_configured,
        bili_cookie: !!cfg.bilibili_music?.cookie_configured,
      });

      const ma = data.runtime?.music_area || {};
      setAreaHint(
        `音乐域：${ma.area || "-"} · 来源：${ma.source_text || "未解析"} · 活跃域：${ma.active_area || "-"} · 默认域：${ma.default_area || "-"}`
      );
      setWebListen(data.runtime?.web_listen ?? null);
      const ps = data.runtime?.playing_state ?? null;
      setPlayingState(ps);
      const savedGid = Number(next["playing_state.default_game_id"]) || 0;
      const matchedPreset = ps?.game_icons.find((p) => p.game_id === savedGid);
      if (matchedPreset) {
        setIconPreview({ ...matchedPreset, found: true });
      } else if (savedGid > 0 && ps?.effective?.game_id === savedGid && ps?.effective?.icon_url) {
        setIconPreview({ game_id: savedGid, name: "", icon_url: ps.effective.icon_url, found: true });
      } else {
        setIconPreview(null);
      }
      setStatus("配置已同步", "success");

      void checkAccount("netease", !!cfg.netease?.cookie_configured);
      void checkAccount("bilibili", !!cfg.bilibili_music?.cookie_configured);
    } catch (e: unknown) {
      setStatus("加载失败", "error");
      toast(errorMessage(e, "加载配置失败"), "error");
    }
  }, [checkAccount, setStatus, toast]);

  useEffect(() => {
    void loadConfig();
  }, [loadConfig]);

  const buildUpdates = () => {
    const num = (k: string, def = 0) => {
      const n = Number(vals[k]);
      return Number.isFinite(n) ? Math.trunc(n) : def;
    };
    const str = (k: string) => String(vals[k] ?? "").trim();

    let proxyValue = "direct";
    if (proxy.mode === "system") proxyValue = "";
    else if (proxy.mode === "manual") {
      const p = Number(proxy.port) || (proxy.scheme === "socks5" ? 7891 : 7890);
      proxyValue = `${proxy.scheme}://${proxy.host.trim() || "127.0.0.1"}:${p}`;
    }

    const updates: Record<string, Record<string, string | number | boolean>> = {
      web_player: {
        url: str("web_player.url"),
        host: str("web_player.host") || String(schema.web_player?.host?.default || "0.0.0.0"),
        port: num("web_player.port") || Number(schema.web_player?.port?.default || 8080),
        token_ttl_seconds: num("web_player.token_ttl_seconds"),
        cookie_max_age_seconds: num("web_player.cookie_max_age_seconds"),
        link_idle_release_seconds: num("web_player.link_idle_release_seconds"),
        send_link_enabled: !!vals["web_player.send_link_enabled"],
        cookie_secure: !!vals["web_player.cookie_secure"],
        admin_path: str("web_player.admin_path") || "/admin",
        admin_session_ttl_seconds: num("web_player.admin_session_ttl_seconds"),
        admin_cookie_secure: !!vals["web_player.admin_cookie_secure"],
      },
      redis: {
        host: str("redis.host"),
        port: num("redis.port", 6379),
        db: num("redis.db", 0),
        decode_responses: !!vals["redis.decode_responses"],
      },
      auto_recall: {
        enabled: !!vals["auto_recall.enabled"],
        delay: num("auto_recall.delay", 30),
      },
      area_join_notify: {
        enabled: !!vals["area_join_notify.enabled"],
        poll_interval_seconds: num("area_join_notify.poll_interval_seconds", 2),
        auto_assign_role_id: str("area_join_notify.auto_assign_role_id"),
        auto_assign_role_name: str("area_join_notify.auto_assign_role_name"),
        message_template: str("area_join_notify.message_template"),
        message_template_leave: str("area_join_notify.message_template_leave"),
      },
      playing_state: {
        enabled: !!vals["playing_state.enabled"],
        sync_music: !!vals["playing_state.sync_music"],
        default_display: str("playing_state.default_display"),
        default_text: str("playing_state.default_text"),
        default_game_id: Math.max(0, num("playing_state.default_game_id", 0)),
        default_music_app: str("playing_state.default_music_app") || "网易云音乐",
      },
      command_cooldown: {
        enabled: !!vals["command_cooldown.enabled"],
        default_seconds: num("command_cooldown.default_seconds"),
        exempt_admins: !!vals["command_cooldown.exempt_admins"],
      },
      oopz: {
        default_area: str("oopz.default_area"),
        default_channel: str("oopz.default_channel"),
        use_announcement_style: !!vals["oopz.use_announcement_style"],
        login_phone: str("oopz.login_phone"),
        login_password: oopzPwd,
        agora_app_id: str("oopz.agora_app_id"),
        agora_init_timeout: num("oopz.agora_init_timeout") || Number(schema.oopz?.agora_init_timeout?.default || 60),
        proxy: proxyValue,
      },
      netease: {
        base_url: str("netease.base_url"),
        audio_download_timeout: num("netease.audio_download_timeout", 120),
        audio_download_retries: num("netease.audio_download_retries", 2),
        audio_quality: str("netease.audio_quality") || String(schema.netease?.audio_quality?.default || "standard"),
      },
      music: {
        auto_play_enabled: !!vals["music.auto_play_enabled"],
        default_volume: num("music.default_volume", 100),
      },
      qq_music: {
        enabled: !!vals["qq_music.enabled"],
        base_url: str("qq_music.base_url"),
      },
      bilibili_music: {
        enabled: !!vals["bilibili_music.enabled"],
      },
    };

    if (str("web_player.admin_password")) updates.web_player.admin_password = str("web_player.admin_password");
    if (str("redis.password")) updates.redis.password = str("redis.password");
    if (str("netease.cookie")) updates.netease.cookie = str("netease.cookie");
    if (str("qq_music.cookie")) updates.qq_music.cookie = str("qq_music.cookie");
    if (str("bilibili_music.cookie")) updates.bilibili_music.cookie = str("bilibili_music.cookie");
    return updates;
  };

  const redirectIfAdminPathChanged = (data: ConfigSaveResponse): boolean => {
    const savedAdminPath = String(data.config?.web_player?.admin_path || "").trim();
    const currentBase = getAdminBase();
    if (savedAdminPath && savedAdminPath !== currentBase) {
      toast(`后台路径已切换为 ${savedAdminPath}，正在跳转...`, "success");
      window.setTimeout(() => {
        window.location.assign(`${savedAdminPath}/config`);
      }, 450);
      return true;
    }
    return false;
  };

  const saveConfig = async () => {
    try {
      const data = await apiReq<ConfigSaveResponse>("/admin/api/config", {
        method: "POST",
        body: JSON.stringify({ updates: buildUpdates(), persist: true }),
      });
      if (Array.isArray(data.errors) && data.errors.length > 0) {
        toast(`部分失败：${data.errors.join(" | ")}`, "error");
      } else {
        toast(
          data.message || "配置已保存",
          data.sync_warning || data.restart_required ? "warning" : "success"
        );
      }
      if (redirectIfAdminPathChanged(data)) return;
      await loadConfig();
    } catch (e: unknown) {
      toast(errorMessage(e, "保存失败"), "error");
    }
  };

  const resetConfig = async () => {
    const ok = await confirm("恢复运行配置", "确认丢弃当前修改并从 config/settings.yaml 重新加载？", { okText: "确认恢复" });
    if (!ok) return;
    try {
      const data = await apiReq<ConfigSaveResponse>("/admin/api/config/reset", { method: "POST", body: "{}" });
      toast(
        data.message || "已恢复 config/settings.yaml",
        data.sync_warning || data.restart_required ? "warning" : "success"
      );
      if (redirectIfAdminPathChanged(data)) return;
      await loadConfig();
    } catch (e: unknown) {
      toast(errorMessage(e, "恢复配置失败"), "error");
    }
  };

  const clearPlayingState = async () => {
    try {
      const data = await apiReq<PlayingStateSnapshot & { message: string }>("/admin/api/playing-state", {
        method: "POST",
        body: JSON.stringify({ action: "clear", persist: true }),
      });
      setPlayingState(data);
      setVals((prev) => ({
        ...prev,
        "playing_state.default_display": data.config.default_display,
        "playing_state.default_text": data.config.default_text,
        "playing_state.default_game_id": data.config.default_game_id,
      }));
      setIconPreview(null);
      toast(data.message, data.synced ? "success" : "warning");
    } catch (e: unknown) {
      toast(errorMessage(e, "清空动态失败"), "error");
    }
  };

  const selectGameIconPreset = (rawVal: string) => {
    const gid = Number(rawVal) || 0;
    setField("playing_state.default_game_id", gid);
    const matched = gameIcons.find((g) => g.game_id === gid);
    if (matched) {
      setIconPreview({ ...matched, found: true });
      if (!String(vals["playing_state.default_display"] ?? "").trim()) {
        setField("playing_state.default_display", "GAME");
      }
    } else if (gid === 0) {
      setIconPreview(null);
    }
  };

  const handleGameIdInputChange = (rawVal: string) => {
    setField("playing_state.default_game_id", rawVal);
    const gid = Number(rawVal) || 0;
    const matched = gameIcons.find((g) => g.game_id === gid);
    setIconPreview(matched ? { ...matched, found: true } : null);
  };

  const previewGameIcon = async () => {
    const gid = Math.trunc(Number(vals["playing_state.default_game_id"]) || 0);
    if (gid <= 0) {
      setIconPreview(null);
      toast("请先输入大于 0 的游戏图标 ID", "error");
      return;
    }
    const local = gameIcons.find((g) => g.game_id === gid);
    if (local) {
      setIconPreview({ ...local, found: true });
      return;
    }
    setIconProbing(true);
    try {
      const data = await apiReq<PlayingStateIconProbeResponse>(`/admin/api/playing-state/icon?game_id=${gid}`);
      setPlayingState(data.playing_state);
      if (data.error) {
        setIconPreview(null);
        toast(data.error, "error");
      } else {
        setIconPreview({
          game_id: gid,
          name: data.name || "",
          icon_url: data.icon_url || "",
          found: !!data.found,
        });
        if (!data.found) toast(`编号 #${gid} 没有对应的官方游戏图标`, "error");
      }
      if (data.restored === false) toast("原动态恢复失败，等待重新同步", "warning");
    } catch (e: unknown) {
      toast(errorMessage(e, "预览图标失败"), "error");
    } finally {
      setIconProbing(false);
    }
  };

  const loginOopz = async () => {
    setOopzStatus("登录中...");
    try {
      const data = await apiReq<OopzLoginResponse>("/admin/api/oopz/login", {
        method: "POST",
        body: JSON.stringify({ phone: String(vals["oopz.login_phone"] || "").trim(), password: oopzPwd }),
      });
      setOopzPwd("");
      const c = data.credentials || {};
      setOopzStatus(`UID ${c.person_uid || "-"} · 设备 ${c.device_id || "-"}`);
      toast("OOPZ 凭据已更新", "success");
      await loadConfig();
    } catch (e: unknown) {
      const msg = errorMessage(e, "登录失败");
      setOopzStatus(msg);
      toast(msg || "OOPZ 登录失败", "error");
    }
  };

  const startQr = async (platform: "netease" | "bilibili") => {
    const isNetease = platform === "netease";
    const setter = isNetease ? setNeteaseQr : setBiliQr;
    const timerRef = isNetease ? neteaseTimer : biliTimer;
    if (timerRef.current) { window.clearInterval(timerRef.current); timerRef.current = null; }
    setter((s) => ({ ...s, busy: true, img: "", link: "", status: "获取二维码...", canSave: false }));
    try {
      const body = isNetease ? JSON.stringify({ base_url: String(vals["netease.base_url"] || "").trim() }) : "{}";
      const data = await apiReq<QrStartResponse>(`/admin/api/${platform}/login/qr`, { method: "POST", body });
      const key = data.key || "";
      const baseUrl = data.base_url || String(vals["netease.base_url"] || "").trim();
      setter((s) => ({
        ...s,
        busy: false,
        img: data.qrimg || "",
        link: data.qrurl || "",
        status: data.message || "等待扫码",
      }));
      const poll = async () => {
        try {
          const chkBody = isNetease ? JSON.stringify({ base_url: baseUrl, key }) : JSON.stringify({ key });
          const res = await apiReq<QrCheckResponse>(`/admin/api/${platform}/login/qr/check`, { method: "POST", body: chkBody });
          if (res.status === "waiting" || res.status === "scanned") {
            setter((s) => ({ ...s, status: res.message || (res.status === "scanned" ? "已扫码，请确认" : "等待扫码") }));
          } else if (res.status === "expired") {
            if (timerRef.current) { window.clearInterval(timerRef.current); timerRef.current = null; }
            setter((s) => ({ ...s, img: "", status: "二维码已过期" }));
          } else if (res.status === "success") {
            if (timerRef.current) { window.clearInterval(timerRef.current); timerRef.current = null; }
            setField(isNetease ? "netease.cookie" : "bilibili_music.cookie", res.cookie || "");
            const prof = res.profile;
            setter((s) => ({
              ...s,
              status: "登录成功，Cookie 已填入",
              canSave: true,
              account: prof?.user_id ? `${prof.nickname || "账号"} (ID: ${prof.user_id})` : s.account,
              accountOk: true,
            }));
            toast(`${isNetease ? "网易云" : "B 站"}扫码成功，点击保存生效`, "success");
          }
        } catch (err: unknown) {
          if (timerRef.current) { window.clearInterval(timerRef.current); timerRef.current = null; }
          setter((s) => ({ ...s, status: errorMessage(err, "检查失败") }));
        }
      };
      timerRef.current = window.setInterval(poll, 2500);
      window.setTimeout(poll, 900);
    } catch (e: unknown) {
      const msg = errorMessage(e, "获取失败");
      setter((s) => ({ ...s, busy: false, status: msg }));
      toast(msg, "error");
    }
  };

  return (
    <div className="ed-chapter">
      <div className="ed-chapter-bar">
        <div className="ed-chapter-bar__left">
          <h2 className="ed-chapter-bar__title">配置</h2>
        </div>
        <div className="ed-chapter-bar__actions">
          <EdButton size="sm" variant="ghost" onClick={loadConfig}>刷新</EdButton>
          <EdButton size="sm" variant="ghost" onClick={resetConfig}>恢复配置</EdButton>
          <EdButton size="sm" variant="primary" onClick={saveConfig}>保存并生效</EdButton>
        </div>
      </div>

      <div className="ed-grid ed-grid--split-aside">
        <aside className="ed-chapter-rail">
          {TABS.map((t) => (
            <button
              key={t.key}
              type="button"
              className={`ed-chapter-tab${tab === t.key ? " is-active" : ""}`}
              onClick={() => setTab(t.key)}
            >
              {tab === t.key && (
                <motion.span
                  layoutId="cfg-rail-bar"
                  className="ed-chapter-tab__bar"
                  transition={{ type: "spring", stiffness: 460, damping: 34 }}
                />
              )}
              <span>{t.label}</span>
            </button>
          ))}
        </aside>

        <div style={{ minWidth: 0 }}>
          <AnimatePresence mode="wait">
            <motion.div
              key={tab}
              initial={{ opacity: 0, y: 10 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -6 }}
              transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
              style={{ display: "grid", gap: 16 }}
            >
              {tab === "basic" && (
                <BasicConfigTab
                  vals={vals}
                  configured={configured}
                  webListen={webListen}
                  setField={setField}
                />
              )}

              {tab === "bot" && (
                <BotConfigTab
                  vals={vals}
                  setField={setField}
                  playingState={playingState}
                  gameIcons={gameIcons}
                  iconPreview={iconPreview}
                  iconProbing={iconProbing}
                  iconPickerOpen={iconPickerOpen}
                  setIconPickerOpen={setIconPickerOpen}
                  onClearPlayingState={clearPlayingState}
                  onSelectGameIconPreset={selectGameIconPreset}
                  onGameIdInputChange={handleGameIdInputChange}
                  onPreviewGameIcon={previewGameIcon}
                />
              )}

              {tab === "music" && (
                <MusicPlatformTab
                  vals={vals}
                  configured={configured}
                  setField={setField}
                  proxy={proxy}
                  setProxy={setProxy}
                  areaHint={areaHint}
                  oopzPwd={oopzPwd}
                  setOopzPwd={setOopzPwd}
                  oopzStatus={oopzStatus}
                  onLoginOopz={loginOopz}
                  neteaseQr={neteaseQr}
                  biliQr={biliQr}
                  onStartQr={startQr}
                  onSaveConfig={saveConfig}
                />
              )}

              {tab === "schedule" && (
                <section className="ed-cell">
                  <div className="ed-label" style={{ marginBottom: 18 }}>
                    <span>进退域通知模板</span>
                  </div>
                  <div className="ed-form-grid">
                    <div className="ed-field ed-field--wide">
                      <label className="ed-field__label">入域消息模板</label>
                      <input
                        className="ed-input"
                        value={String(vals["area_join_notify.message_template"] ?? "")}
                        placeholder="欢迎 {name} 加入"
                        onChange={(e) => setField("area_join_notify.message_template", e.target.value)}
                      />
                    </div>
                    <div className="ed-field ed-field--wide">
                      <label className="ed-field__label">退域消息模板</label>
                      <input
                        className="ed-input"
                        value={String(vals["area_join_notify.message_template_leave"] ?? "")}
                        placeholder="{name} 已退出域"
                        onChange={(e) => setField("area_join_notify.message_template_leave", e.target.value)}
                      />
                    </div>
                  </div>
                </section>
              )}
            </motion.div>
          </AnimatePresence>
        </div>
      </div>
    </div>
  );
}
