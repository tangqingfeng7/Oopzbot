import React, { useCallback, useEffect, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { Mail, Plus } from "lucide-react";
import { AreaStrip, EdButton } from "../components/EditorialPrimitives";
import { apiReq, applyAreaOrder, saveAreaOrder, setPendingArticleTarget, type AreaItem } from "../lib/api";
import { useApp } from "../lib/context";
import {
  errorMessage,
  type AccessibleMembersResponse,
  type AreaConfigData,
  type AreaConfigForm,
  type AreaConfigResponse,
  type AreaInviteItem,
  type AreaInvitesResponse,
  type AreaMetaResponse,
  type AreasListResponse,
  type ChannelItem,
  type ChannelSettingsResponse,
  type ChannelsListResponse,
  type EditableChannel,
  type OnlineMemberItem,
  type OnlineMembersResponse,
  type RoleItem,
  type VoiceChannelItem,
  type VoiceChannelsResponse,
} from "../lib/types";
import { AreaChannelsGrid, type DispatchTarget } from "./areas/AreaChannelsGrid";
import { AreaConfigCard } from "./areas/AreaConfigCard";
import {
  CreateChannelSheet,
  EditChannelSheet,
  InvitesInboxSheet,
  VoiceDispatchSheet,
} from "./areas/AreaModals";
import { JoinAreaDialog } from "./areas/JoinAreaDialog";

interface AreaDetailSnapshot {
  roles: RoleItem[];
  channels: ChannelItem[];
  voiceChannels: VoiceChannelItem[];
  ac: AreaConfigForm;
  ts: number;
}

const EMPTY_AC: AreaConfigForm = {
  name: "",
  default_channel: "",
  auto_assign_role_id: "",
  auto_assign_role_name: "",
  welcome_message: "",
  leave_message: "",
  admin_uids: "",
  plugins_enabled: "",
  plugins_disabled: "",
  use_announcement_style: "",
  plugin_settings: {},
};

const AREA_DETAIL_CACHE_TTL_MS = 30_000;
let _cachedAreasList: AreaItem[] = [];
let _cachedInvitesList: AreaInviteItem[] = [];
const _cachedAreaDetails = new Map<string, AreaDetailSnapshot>();

const UNLIMITED_MAX_MEMBER = 2147483647;

function formatEditableMaxMember(raw: unknown): number | string {
  const num = Number(raw);
  if (!Number.isFinite(num) || num <= 0 || num >= UNLIMITED_MAX_MEMBER) {
    return "";
  }
  return Math.trunc(num);
}

export function AreasPage() {
  const { setStatus, toast, confirm, hasPlugin, navigate } = useApp();
  const showScreenShare = hasPlugin("screen-share");
  const reduceMotion = useReducedMotion();

  const initialArea = _cachedAreasList[0]?.id || "";
  const initialSnap = initialArea ? _cachedAreaDetails.get(initialArea) : undefined;

  const [areas, setAreas] = useState<AreaItem[]>(_cachedAreasList);
  const [currentArea, setCurrentArea] = useState(initialArea);
  const [switchDir, setSwitchDir] = useState(1);
  const [invites, setInvites] = useState<AreaInviteItem[]>(_cachedInvitesList);
  const [roles, setRoles] = useState<RoleItem[]>(initialSnap?.roles || []);
  const [channels, setChannels] = useState<ChannelItem[]>(initialSnap?.channels || []);
  const [voiceChannels, setVoiceChannels] = useState<VoiceChannelItem[]>(initialSnap?.voiceChannels || []);
  const [rolesReady, setRolesReady] = useState<boolean>(Boolean(initialSnap));
  const [channelsReady, setChannelsReady] = useState<boolean>(Boolean(initialSnap));
  const [detailLoading, setDetailLoading] = useState(!initialSnap);
  const detailSeqRef = useRef(0);
  const currentAreaRef = useRef(currentArea);
  currentAreaRef.current = currentArea;

  const [ac, setAc] = useState<AreaConfigForm>(initialSnap?.ac || EMPTY_AC);
  const [acAreaId, setAcAreaId] = useState<string>("");
  const [acLoaded, setAcLoaded] = useState<boolean>(false);
  const [acLoadError, setAcLoadError] = useState<string>("");

  const [invitesOpen, setInvitesOpen] = useState(false);
  const [joinOpen, setJoinOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [newCh, setNewCh] = useState({ name: "", type: "text", secret: false });

  const [editCh, setEditCh] = useState<EditableChannel | null>(null);
  const [onlineMembers, setOnlineMembers] = useState<OnlineMemberItem[]>([]);
  const [selectedAccessUids, setSelectedAccessUids] = useState<Set<string>>(new Set());
  const [initialAccessUids, setInitialAccessUids] = useState<Set<string>>(new Set());

  const [dispatchInfo, setDispatchInfo] = useState<DispatchTarget | null>(null);

  const loadAreaDetail = useCallback(async (areaId: string, opts?: { force?: boolean }) => {
    if (!areaId || currentAreaRef.current !== areaId) return;
    const seq = ++detailSeqRef.current;
    const cached = !opts?.force ? _cachedAreaDetails.get(areaId) : undefined;
    const warm = Boolean(cached && Date.now() - cached.ts < AREA_DETAIL_CACHE_TTL_MS);

    if (cached && warm) {
      setRoles(cached.roles);
      setChannels(cached.channels);
      setVoiceChannels(cached.voiceChannels);
      setRolesReady(true);
      setChannelsReady(true);
      setAc(cached.ac);
      setDetailLoading(false);
    } else {
      const stale = _cachedAreaDetails.get(areaId);
      setRoles([]);
      setChannels([]);
      setVoiceChannels([]);
      setRolesReady(false);
      setChannelsReady(false);
      setAc(stale ? stale.ac : EMPTY_AC);
      setDetailLoading(true);
    }
    // 缓存仅作只读预览，最新域配置返回后再开放编辑和保存。
    setAcAreaId("");
    setAcLoaded(false);
    setAcLoadError("");

    const isCurrent = () => seq === detailSeqRef.current && currentAreaRef.current === areaId;
    const updateCache = (patch: Partial<AreaDetailSnapshot>) => {
      const prev = _cachedAreaDetails.get(areaId);
      _cachedAreaDetails.set(areaId, {
        roles: patch.roles ?? prev?.roles ?? [],
        channels: patch.channels ?? prev?.channels ?? [],
        voiceChannels: patch.voiceChannels ?? prev?.voiceChannels ?? [],
        ac: patch.ac ?? prev?.ac ?? EMPTY_AC,
        ts: Date.now(),
      });
    };

    const metaPromise = apiReq<AreaMetaResponse>(`/admin/api/areas/${encodeURIComponent(areaId)}/meta`)
      .catch((): AreaMetaResponse => ({ roles: [] }))
      .then((metaRes) => {
        if (!isCurrent()) return;
        const nextRoles = metaRes.roles || [];
        setRoles(nextRoles);
        setRolesReady(true);
        updateCache({ roles: nextRoles });
      });

    const chPromise = apiReq<ChannelsListResponse>(`/admin/api/channels?area=${encodeURIComponent(areaId)}`)
      .catch((): ChannelsListResponse => ({ channels: [] }))
      .then((chRes) => {
        if (!isCurrent()) return;
        const nextChannels = chRes.channels || [];
        setChannels(nextChannels);
        setChannelsReady(true);
        updateCache({ channels: nextChannels });
      });

    const vcPromise = apiReq<VoiceChannelsResponse>(`/admin/api/voice-channels?area=${encodeURIComponent(areaId)}`)
      .catch((): VoiceChannelsResponse => ({ voice_channels: [] }))
      .then((vcRes) => {
        if (!isCurrent()) return;
        const nextVoiceChannels = vcRes.voice_channels || [];
        setVoiceChannels(nextVoiceChannels);
        updateCache({ voiceChannels: nextVoiceChannels });
      });

    const cfgPromise = apiReq<AreaConfigResponse>(`/admin/api/area-configs/${encodeURIComponent(areaId)}`)
      .then((res) => {
        if (!isCurrent()) return;
        const c: AreaConfigData = res.configured === false ? {} : (res.config || {});
        const ann = c.use_announcement_style;
        const rawPluginSettings =
          c.plugin_settings && typeof c.plugin_settings === "object"
            ? { ...c.plugin_settings }
            : {};
        const nextAc: AreaConfigForm = {
          name: c.name || "",
          default_channel: c.default_channel || "",
          auto_assign_role_id: c.auto_assign_role_id || "",
          auto_assign_role_name: c.auto_assign_role_name || "",
          welcome_message: c.welcome_message || "",
          leave_message: c.leave_message || "",
          admin_uids: (c.admin_uids || []).join(", "),
          plugins_enabled: (c.plugins_enabled || []).join(", "),
          plugins_disabled: (c.plugins_disabled || []).join(", "),
          use_announcement_style: ann === true ? "true" : ann === false ? "false" : "",
          plugin_settings: rawPluginSettings,
        };
        updateCache({ ac: nextAc });
        setAc(nextAc);
        setAcAreaId(areaId);
        setAcLoaded(true);
        setAcLoadError("");
        setDetailLoading(false);
      })
      .catch((err: unknown) => {
        if (!isCurrent()) return;
        const errMsg = errorMessage(err, "读取域配置失败");
        const prevSnap = _cachedAreaDetails.get(areaId);
        setAc(prevSnap ? prevSnap.ac : EMPTY_AC);
        setAcAreaId("");
        setAcLoaded(false);
        setAcLoadError(errMsg);
        setDetailLoading(false);
        toast(`读取域配置失败：${errMsg}`, "error");
      });

    try {
      await Promise.all([metaPromise, chPromise, vcPromise, cfgPromise]);
    } finally {
      if (isCurrent()) setDetailLoading(false);
    }
  }, [toast]);

  const loadAll = useCallback(async (preferredArea?: string) => {
    try {
      const [aRes, invRes] = await Promise.all([
        apiReq<AreasListResponse>("/admin/api/areas"),
        apiReq<AreaInvitesResponse>("/admin/api/area-invites").catch(() => ({ invites: [] })),
      ]);
      const ordered = applyAreaOrder<AreaItem>(aRes.areas || []);
      const nextInvites = invRes.invites || [];
      _cachedAreasList = ordered;
      _cachedInvitesList = nextInvites;
      setAreas(ordered);
      setInvites(nextInvites);
      const target = preferredArea && ordered.some((a) => a.id === preferredArea)
        ? preferredArea
        : ordered.some((a) => a.id === currentArea)
          ? currentArea
          : (ordered[0]?.id || "");
      currentAreaRef.current = target;
      setCurrentArea(target);
      if (target) await loadAreaDetail(target, { force: true });
      else setDetailLoading(false);
      setStatus("已同步", "success");
    } catch (e: unknown) {
      setDetailLoading(false);
      toast(errorMessage(e, "加载域列表失败"), "error");
    }
  }, [currentArea, loadAreaDetail, setStatus, toast]);

  useEffect(() => {
    void loadAll();
  }, []);

  const splitList = (s: string) => s.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);

  const saveAreaConfig = async () => {
    const targetArea = currentArea;
    if (!targetArea) return;
    if (!acLoaded || acLoadError || acAreaId !== targetArea) {
      toast("域配置尚未读取成功，请先重新加载后再保存", "warning");
      return;
    }
    const annVal = ac.use_announcement_style === "true" ? true : ac.use_announcement_style === "false" ? false : null;
    try {
      await apiReq(`/admin/api/area-configs/${encodeURIComponent(targetArea)}`, {
        method: "POST",
        body: JSON.stringify({
          name: ac.name.trim(),
          default_channel: ac.default_channel.trim(),
          auto_assign_role_id: ac.auto_assign_role_id.trim(),
          auto_assign_role_name: ac.auto_assign_role_name.trim(),
          welcome_message: ac.welcome_message.trim(),
          leave_message: ac.leave_message.trim(),
          admin_uids: splitList(ac.admin_uids),
          plugins_enabled: splitList(ac.plugins_enabled),
          plugins_disabled: splitList(ac.plugins_disabled),
          plugin_settings: ac.plugin_settings,
          use_announcement_style: annVal,
        }),
      });
      const existingSnap = _cachedAreaDetails.get(targetArea);
      _cachedAreaDetails.set(targetArea, {
        roles: existingSnap?.roles || roles,
        channels: existingSnap?.channels || channels,
        voiceChannels: existingSnap?.voiceChannels || voiceChannels,
        ac: { ...ac },
        ts: Date.now(),
      });
      toast("域配置已保存", "success");
    } catch (e: unknown) {
      toast(errorMessage(e, "保存域配置失败"), "error");
    }
  };

  const deleteAreaConfig = async () => {
    const targetArea = currentArea;
    if (!targetArea) return;
    if (!(await confirm("删除域配置", "确认删除该域的独立配置并回退到全局默认？", { okText: "确认删除" }))) return;
    try {
      await apiReq(`/admin/api/area-configs/${encodeURIComponent(targetArea)}`, { method: "DELETE" });
      _cachedAreaDetails.delete(targetArea);
      toast("域配置已删除", "warning");
      if (currentAreaRef.current === targetArea) {
        await loadAreaDetail(targetArea, { force: true });
      }
    } catch (e: unknown) {
      toast(errorMessage(e, "删除域配置失败"), "error");
    }
  };

  const leaveArea = async () => {
    const targetArea = currentArea;
    if (!targetArea) return;
    const aName = areas.find((a) => a.id === targetArea)?.name || targetArea;
    if (!(await confirm("退出当前域", `确认让 Bot 退出「${aName}」？`, { okText: "确认退出" }))) return;
    try {
      await apiReq("/admin/api/areas/leave", { method: "POST", body: JSON.stringify({ area: targetArea }) });
      _cachedAreaDetails.delete(targetArea);
      toast("已退出域", "warning");
      if (currentAreaRef.current === targetArea) {
        currentAreaRef.current = "";
        setCurrentArea("");
      }
      await loadAll();
    } catch (e: unknown) {
      toast(errorMessage(e, "退出域失败"), "error");
    }
  };

  const openEditChannel = async (ch: ChannelItem) => {
    try {
      const [sRes, amRes, olRes] = await Promise.all([
        apiReq<ChannelSettingsResponse>(`/admin/api/channels/${encodeURIComponent(ch.id)}/settings`),
        apiReq<AccessibleMembersResponse>(`/admin/api/channels/${encodeURIComponent(ch.id)}/accessible-members`).catch(() => ({ members: [] })),
        apiReq<OnlineMembersResponse>(`/admin/api/online-members?area=${encodeURIComponent(currentArea)}`).catch(() => ({ members: [] })),
      ]);
      const s = sRes.settings || {};
      const settingUids = Array.isArray(s.accessibleMembers)
        ? s.accessibleMembers
        : Array.isArray(s.accessible_members)
          ? s.accessible_members
          : [];
      const mergedUids = new Set<string>([
        ...settingUids.map((uid) => String(uid || "").trim()).filter(Boolean),
        ...(amRes.members || []).map((m) => String(m.uid || "").trim()).filter(Boolean),
      ]);
      setEditCh({
        id: ch.id,
        type: String(ch.type || "TEXT").toUpperCase(),
        name: s.name || ch.name || "",
        maxMember: formatEditableMaxMember(s.maxMember),
        textGapSecond: s.textGapSecond || 0,
        articleGapSecond: s.articleGapSecond || 0,
        commentGapSecond: s.commentGapSecond || 0,
        voiceQuality: s.voiceQuality || "64k",
        voiceDelay: s.voiceDelay || "LOW",
        secret: !!s.secret,
        hasPassword: !!s.hasPassword,
        password: s.password || "",
      });
      setOnlineMembers(olRes.members || []);
      setInitialAccessUids(mergedUids);
      setSelectedAccessUids(new Set(mergedUids));
    } catch (e: unknown) {
      toast(errorMessage(e, "读取频道设置失败"), "error");
    }
  };

  const saveEditChannel = async () => {
    if (!editCh || !editCh.name.trim()) {
      toast("频道名不能为空", "warning");
      return;
    }
    const isVoice = editCh.type === "VOICE" || editCh.type === "AUDIO";
    const isArticle = editCh.type === "ARTICLE";
    const body: Record<string, unknown> = {
      area: currentArea,
      name: editCh.name.trim(),
      secret: !!editCh.secret,
      hasPassword: !!editCh.hasPassword,
      password: editCh.hasPassword ? editCh.password : "",
    };
    if (isArticle) {
      body.articleGapSecond = Number(editCh.articleGapSecond) || 0;
      body.commentGapSecond = Number(editCh.commentGapSecond) || 0;
    } else if (isVoice) {
      const rawMax = String(editCh.maxMember ?? "").trim();
      if (rawMax === "") {
        body.maxMember = UNLIMITED_MAX_MEMBER;
      } else {
        const parsedMax = Number(rawMax);
        if (!Number.isInteger(parsedMax) || parsedMax < 1 || parsedMax > UNLIMITED_MAX_MEMBER) {
          toast("人数上限请填写正整数，留空表示不限", "warning");
          return;
        }
        body.maxMember = parsedMax;
      }
      body.textGapSecond = Number(editCh.textGapSecond) || 0;
    } else {
      body.textGapSecond = Number(editCh.textGapSecond) || 0;
    }
    const accessMembersChanged =
      selectedAccessUids.size !== initialAccessUids.size ||
      Array.from(selectedAccessUids).some((uid) => !initialAccessUids.has(uid));
    if (body.secret && accessMembersChanged) {
      body.accessibleMembers = Array.from(selectedAccessUids);
    }
    if (isVoice) {
      body.voiceQuality = editCh.voiceQuality;
      body.voiceDelay = editCh.voiceDelay;
    }
    try {
      await apiReq(`/admin/api/channels/${encodeURIComponent(editCh.id)}/settings`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      setEditCh(null);
      toast("频道设置已保存", "success");
      await loadAreaDetail(currentArea, { force: true });
    } catch (e: unknown) {
      toast(errorMessage(e, "保存频道设置失败"), "error");
    }
  };

  const deleteChannel = async (ch: ChannelItem) => {
    if (!(await confirm("删除频道", `确认删除频道「${ch.name}」？`, { okText: "确认删除" }))) return;
    try {
      await apiReq(`/admin/api/channels/${encodeURIComponent(ch.id)}`, {
        method: "DELETE",
        body: JSON.stringify({ area: currentArea }),
      });
      toast("频道已删除", "warning");
      await loadAreaDetail(currentArea, { force: true });
    } catch (e: unknown) {
      toast(errorMessage(e, "删除频道失败"), "error");
    }
  };

  const submitCreateChannel = async () => {
    if (!newCh.name.trim()) {
      toast("请输入频道名称", "warning");
      return;
    }
    try {
      await apiReq("/admin/api/channels/create", {
        method: "POST",
        body: JSON.stringify({ area: currentArea, name: newCh.name.trim(), type: newCh.type, secret: !!newCh.secret }),
      });
      setCreateOpen(false);
      toast("频道已创建", "success");
      await loadAreaDetail(currentArea, { force: true });
    } catch (e: unknown) {
      toast(errorMessage(e, "创建频道失败"), "error");
    }
  };

  const confirmDispatch = async () => {
    if (!dispatchInfo?.to) {
      toast("请选择目标频道", "warning");
      return;
    }
    try {
      await apiReq("/admin/api/voice-channels/dispatch", {
        method: "POST",
        body: JSON.stringify({
          area: currentArea,
          target: dispatchInfo.uid,
          to_channel: dispatchInfo.to,
          from_channel: dispatchInfo.from,
        }),
      });
      setDispatchInfo(null);
      toast("已调度", "success");
      await loadAreaDetail(currentArea, { force: true });
    } catch (e: unknown) {
      toast(errorMessage(e, "调度失败"), "error");
    }
  };

  const refreshInvites = async () => {
    try {
      const invRes = await apiReq<AreaInvitesResponse>("/admin/api/area-invites");
      setInvites(invRes.invites || []);
      toast("邀请列表已刷新", "success");
    } catch (e: unknown) {
      toast(errorMessage(e, "刷新邀请失败"), "error");
    }
  };

  const acceptInvite = async (inv: AreaInviteItem) => {
    if (!(await confirm("接受域邀请", `确认加入「${inv.areaName || inv.area || inv.code}」？`, { danger: false, okText: "接受邀请" }))) return;
    try {
      await apiReq("/admin/api/area-invites/accept", { method: "POST", body: JSON.stringify({ code: inv.code }) });
      toast("已加入该域", "success");
      await loadAll(inv.area);
    } catch (e: unknown) {
      toast(errorMessage(e, "接受邀请失败"), "error");
      try {
        const invRes = await apiReq<AreaInvitesResponse>("/admin/api/area-invites");
        const nextInvites = invRes.invites || [];
        _cachedInvitesList = nextInvites;
        setInvites(nextInvites);
      } catch {
        // ignore follow-up refresh error
      }
    }
  };

  const rejectInvite = async (inv: AreaInviteItem) => {
    if (!(await confirm("拒绝域邀请", `确认拒绝「${inv.areaName || inv.area}」的邀请？`, { okText: "确认拒绝" }))) return;
    try {
      await apiReq("/admin/api/area-invites/reject", { method: "POST", body: JSON.stringify({ code: inv.code }) });
      toast("已拒绝该邀请", "info");
      await loadAll();
    } catch (e: unknown) {
      toast(errorMessage(e, "拒绝邀请失败"), "error");
    }
  };

  return (
    <div className="ed-chapter">
      <div className="ed-chapter-bar">
        <div className="ed-chapter-bar__left">
          <h2 className="ed-chapter-bar__title">域管理</h2>
        </div>
        <div className="ed-chapter-bar__actions">
          <button
            type="button"
            className={`ed-btn ed-btn--sm ed-btn--ghost ed-invite-btn${invites.length > 0 ? " has-pending" : ""}`}
            onClick={() => setInvitesOpen(true)}
          >
            <Mail size={14} aria-hidden="true" />
            <span>域邀请</span>
            {invites.length > 0 && <span className="ed-invite-btn__badge">{invites.length}</span>}
          </button>
          <button
            type="button"
            className="ed-btn ed-btn--sm ed-btn--primary ed-invite-btn"
            onClick={() => setJoinOpen(true)}
          >
            <Plus size={14} aria-hidden="true" />
            <span>加入域</span>
          </button>
          <EdButton size="sm" variant="ghost" onClick={() => loadAll()}>刷新</EdButton>
          <EdButton size="sm" variant="danger" disabled={!currentArea} onClick={leaveArea}>退出当前域</EdButton>
        </div>
      </div>

      <AreaStrip
        areas={areas}
        value={currentArea}
        onChange={(id) => {
          if (id === currentArea) return;
          const oldIdx = areas.findIndex((a) => a.id === currentArea);
          const newIdx = areas.findIndex((a) => a.id === id);
          setSwitchDir(newIdx >= oldIdx ? 1 : -1);
          currentAreaRef.current = id;
          setCurrentArea(id);
          void loadAreaDetail(id);
        }}
        onReorder={(next) => {
          _cachedAreasList = next;
          setAreas(next);
          saveAreaOrder(next.map((a) => a.id));
        }}
      />

      <AnimatePresence mode="wait" initial={false}>
        <motion.div
          key={currentArea || "__empty__"}
          style={{ display: "grid", gap: 18 }}
          initial={reduceMotion ? { opacity: 0 } : { opacity: 0, x: switchDir * 16 }}
          animate={{ opacity: 1, x: 0 }}
          exit={reduceMotion ? { opacity: 0 } : { opacity: 0, x: switchDir * -12 }}
          transition={{ duration: reduceMotion ? 0.1 : 0.18, ease: [0.22, 1, 0.36, 1] }}
        >
          {detailLoading ? (
            <>
              <section className="ed-cell ed-area-skeleton">
                <div className="ed-skel-line" style={{ width: 96, height: 14, marginBottom: 20 }} />
                <div className="ed-form-grid">
                  {Array.from({ length: 6 }).map((_, idx) => (
                    <div key={idx} className="ed-skel-line" style={{ height: 42, borderRadius: 12 }} />
                  ))}
                </div>
              </section>
              <div className="ed-grid ed-grid--2">
                <section className="ed-cell ed-area-skeleton" style={{ minHeight: 200 }}>
                  <div className="ed-skel-line" style={{ width: 88, height: 14, marginBottom: 16 }} />
                  <div style={{ display: "grid", gap: 10 }}>
                    <div className="ed-skel-line" style={{ height: 38, borderRadius: 10 }} />
                    <div className="ed-skel-line" style={{ height: 38, borderRadius: 10 }} />
                    <div className="ed-skel-line" style={{ height: 38, borderRadius: 10 }} />
                  </div>
                </section>
                <section className="ed-cell ed-area-skeleton" style={{ minHeight: 200 }}>
                  <div className="ed-skel-line" style={{ width: 88, height: 14, marginBottom: 16 }} />
                  <div style={{ display: "grid", gap: 10 }}>
                    <div className="ed-skel-line" style={{ height: 52, borderRadius: 12 }} />
                    <div className="ed-skel-line" style={{ height: 52, borderRadius: 12 }} />
                  </div>
                </section>
              </div>
            </>
          ) : (
            <>
              <AreaConfigCard
                ac={ac}
                setAc={setAc}
                channels={channels}
                roles={roles}
                channelsReady={channelsReady}
                rolesReady={rolesReady}
                showScreenShare={showScreenShare}
                canSave={acLoaded && !acLoadError && acAreaId === currentArea}
                configError={acLoadError}
                onRetryLoad={() => void loadAreaDetail(currentArea, { force: true })}
                onSave={saveAreaConfig}
                onDelete={deleteAreaConfig}
              />

              <AreaChannelsGrid
                channels={channels}
                voiceChannels={voiceChannels}
                onOpenCreateChannel={() => {
                  setNewCh({ name: "", type: "text", secret: false });
                  setCreateOpen(true);
                }}
                onBrowseArticles={(channelId) => {
                  setPendingArticleTarget(currentArea, channelId);
                  navigate("articles");
                }}
                onEditChannel={openEditChannel}
                onDeleteChannel={deleteChannel}
                onDispatchUser={setDispatchInfo}
              />
            </>
          )}
        </motion.div>
      </AnimatePresence>

      <CreateChannelSheet
        open={createOpen}
        newCh={newCh}
        setNewCh={setNewCh}
        onClose={() => setCreateOpen(false)}
        onSubmit={submitCreateChannel}
      />

      <EditChannelSheet
        editCh={editCh}
        setEditCh={setEditCh}
        onlineMembers={onlineMembers}
        selectedAccessUids={selectedAccessUids}
        setSelectedAccessUids={setSelectedAccessUids}
        onClose={() => setEditCh(null)}
        onSave={saveEditChannel}
      />

      <VoiceDispatchSheet
        dispatchInfo={dispatchInfo}
        setDispatchInfo={setDispatchInfo}
        voiceChannels={voiceChannels}
        onClose={() => setDispatchInfo(null)}
        onConfirm={confirmDispatch}
      />

      <InvitesInboxSheet
        open={invitesOpen}
        invites={invites}
        onClose={() => setInvitesOpen(false)}
        onOpenJoinById={() => {
          setInvitesOpen(false);
          setJoinOpen(true);
        }}
        onRefresh={refreshInvites}
        onAccept={acceptInvite}
        onReject={rejectInvite}
      />

      <JoinAreaDialog
        open={joinOpen}
        onClose={() => setJoinOpen(false)}
        onJoined={async (areaId, message) => {
          toast(message, "success");
          await loadAll(areaId);
        }}
      />
    </div>
  );
}
