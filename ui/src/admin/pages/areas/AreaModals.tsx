import React from "react";
import { RefreshCw } from "lucide-react";
import { EdButton, EditorialSelect, SlideSheet, ToggleSwitch } from "../../components/EditorialPrimitives";
import type { AreaInviteItem, EditableChannel, OnlineMemberItem, VoiceChannelItem } from "../../lib/types";
import type { DispatchTarget } from "./AreaChannelsGrid";

export function CreateChannelSheet({
  open,
  newCh,
  setNewCh,
  onClose,
  onSubmit,
}: {
  open: boolean;
  newCh: { name: string; type: string; secret: boolean };
  setNewCh: React.Dispatch<React.SetStateAction<{ name: string; type: string; secret: boolean }>>;
  onClose: () => void;
  onSubmit: () => void;
}) {
  return (
    <SlideSheet
      open={open}
      title="创建频道"
      onClose={onClose}
      footer={
        <>
          <EdButton variant="ghost" onClick={onClose}>取消</EdButton>
          <EdButton variant="primary" onClick={onSubmit}>创建</EdButton>
        </>
      }
    >
      <div style={{ display: "grid", gap: 16 }}>
        <div className="ed-field">
          <label className="ed-field__label">频道名称</label>
          <input className="ed-input" value={newCh.name} onChange={(e) => setNewCh({ ...newCh, name: e.target.value })} />
        </div>
        <div className="ed-field">
          <label className="ed-field__label">频道类型</label>
          <EditorialSelect
            value={newCh.type}
            onChange={(t) => setNewCh({ ...newCh, type: t })}
            options={[
              { value: "text", label: "文字频道" },
              { value: "voice", label: "语音频道" },
              { value: "article", label: "帖子频道" },
            ]}
          />
        </div>
        <div className="ed-switch-row">
          <span className="ed-field__label">私密频道</span>
          <ToggleSwitch checked={newCh.secret} onChange={(v) => setNewCh({ ...newCh, secret: v })} />
        </div>
      </div>
    </SlideSheet>
  );
}

export function EditChannelSheet({
  editCh,
  setEditCh,
  onlineMembers,
  selectedAccessUids,
  setSelectedAccessUids,
  onClose,
  onSave,
}: {
  editCh: EditableChannel | null;
  setEditCh: React.Dispatch<React.SetStateAction<EditableChannel | null>>;
  onlineMembers: OnlineMemberItem[];
  selectedAccessUids: Set<string>;
  setSelectedAccessUids: React.Dispatch<React.SetStateAction<Set<string>>>;
  onClose: () => void;
  onSave: () => void;
}) {
  return (
    <SlideSheet
      open={!!editCh}
      title={editCh ? `编辑 · ${editCh.name}` : "编辑频道"}
      onClose={onClose}
      footer={
        <>
          <EdButton variant="ghost" onClick={onClose}>取消</EdButton>
          <EdButton variant="primary" onClick={onSave}>保存</EdButton>
        </>
      }
    >
      {editCh && (
        <div style={{ display: "grid", gap: 14 }}>
          <div className="ed-field">
            <label className="ed-field__label">频道名称</label>
            <input className="ed-input" value={editCh.name} onChange={(e) => setEditCh({ ...editCh, name: e.target.value })} />
          </div>
          {editCh.type === "ARTICLE" ? (
            <div className="ed-form-grid">
              <div className="ed-field">
                <label className="ed-field__label">发帖间隔（秒）</label>
                <input className="ed-input" type="number" value={editCh.articleGapSecond} onChange={(e) => setEditCh({ ...editCh, articleGapSecond: e.target.value })} />
              </div>
              <div className="ed-field">
                <label className="ed-field__label">评论间隔（秒）</label>
                <input className="ed-input" type="number" value={editCh.commentGapSecond} onChange={(e) => setEditCh({ ...editCh, commentGapSecond: e.target.value })} />
              </div>
            </div>
          ) : editCh.type === "VOICE" || editCh.type === "AUDIO" ? (
            <div className="ed-form-grid">
              <div className="ed-field">
                <label className="ed-field__label">人数上限（留空不限）</label>
                <input
                  className="ed-input"
                  type="number"
                  min={1}
                  placeholder="不限"
                  value={editCh.maxMember}
                  onChange={(e) => setEditCh({ ...editCh, maxMember: e.target.value })}
                />
              </div>
              <div className="ed-field">
                <label className="ed-field__label">慢速模式（秒）</label>
                <input className="ed-input" type="number" value={editCh.textGapSecond} onChange={(e) => setEditCh({ ...editCh, textGapSecond: e.target.value })} />
              </div>
            </div>
          ) : (
            <div className="ed-field">
              <label className="ed-field__label">慢速模式（秒）</label>
              <input className="ed-input" type="number" value={editCh.textGapSecond} onChange={(e) => setEditCh({ ...editCh, textGapSecond: e.target.value })} />
            </div>
          )}
          {(editCh.type === "VOICE" || editCh.type === "AUDIO") && (
            <div className="ed-form-grid">
              <div className="ed-field">
                <label className="ed-field__label">语音质量</label>
                <EditorialSelect
                  value={editCh.voiceQuality}
                  onChange={(v) => setEditCh({ ...editCh, voiceQuality: v })}
                  options={[{ value: "32k", label: "32k" }, { value: "64k", label: "64k" }, { value: "128k", label: "128k" }]}
                />
              </div>
              <div className="ed-field">
                <label className="ed-field__label">语音延迟</label>
                <EditorialSelect
                  value={editCh.voiceDelay}
                  onChange={(v) => setEditCh({ ...editCh, voiceDelay: v })}
                  options={[{ value: "LOW", label: "低" }, { value: "NORMAL", label: "普通" }, { value: "HIGH", label: "高" }]}
                />
              </div>
            </div>
          )}
          <div className="ed-switch-row">
            <span className="ed-field__label">私密频道</span>
            <ToggleSwitch checked={editCh.secret} onChange={(v) => setEditCh({ ...editCh, secret: v })} />
          </div>
          <div className="ed-switch-row">
            <span className="ed-field__label">启用密码</span>
            <ToggleSwitch checked={editCh.hasPassword} onChange={(v) => setEditCh({ ...editCh, hasPassword: v })} />
          </div>
          {editCh.hasPassword && (
            <div className="ed-field">
              <label className="ed-field__label">频道密码</label>
              <input className="ed-input" value={editCh.password} onChange={(e) => setEditCh({ ...editCh, password: e.target.value })} />
            </div>
          )}
          {editCh.secret && (
            <div>
              <div className="ed-label" style={{ marginBottom: 8 }}>
                <span>ACCESSIBLE MEMBERS</span>
                <span className="ed-label__zh">可访问在线成员</span>
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {onlineMembers.map((m) => {
                  const sel = selectedAccessUids.has(m.uid);
                  return (
                    <EdButton
                      key={m.uid}
                      size="sm"
                      variant={sel ? "primary" : "ghost"}
                      onClick={() => {
                        const next = new Set(selectedAccessUids);
                        if (sel) next.delete(m.uid); else next.add(m.uid);
                        setSelectedAccessUids(next);
                      }}
                    >
                      {m.name}
                    </EdButton>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </SlideSheet>
  );
}

export function VoiceDispatchSheet({
  dispatchInfo,
  setDispatchInfo,
  voiceChannels,
  onClose,
  onConfirm,
}: {
  dispatchInfo: DispatchTarget | null;
  setDispatchInfo: React.Dispatch<React.SetStateAction<DispatchTarget | null>>;
  voiceChannels: VoiceChannelItem[];
  onClose: () => void;
  onConfirm: () => void;
}) {
  return (
    <SlideSheet
      open={!!dispatchInfo}
      title="调度语音频道"
      onClose={onClose}
      footer={
        <>
          <EdButton variant="ghost" onClick={onClose}>取消</EdButton>
          <EdButton variant="primary" onClick={onConfirm}>确认调度</EdButton>
        </>
      }
    >
      {dispatchInfo && (
        <div style={{ display: "grid", gap: 14 }}>
          <div style={{ fontSize: 13.5, color: "var(--ink-soft)" }}>将「{dispatchInfo.name}」调度到：</div>
          <EditorialSelect
            value={dispatchInfo.to}
            onChange={(v) => setDispatchInfo({ ...dispatchInfo, to: v })}
            options={voiceChannels
              .filter((vc) => vc.id !== dispatchInfo.from)
              .map((vc) => ({ value: vc.id, label: vc.name }))}
          />
        </div>
      )}
    </SlideSheet>
  );
}

export function InvitesInboxSheet({
  open,
  invites,
  onClose,
  onOpenJoinById,
  onRefresh,
  onAccept,
  onReject,
}: {
  open: boolean;
  invites: AreaInviteItem[];
  onClose: () => void;
  onOpenJoinById: () => void;
  onRefresh: () => void;
  onAccept: (inv: AreaInviteItem) => void;
  onReject: (inv: AreaInviteItem) => void;
}) {
  return (
    <SlideSheet
      open={open}
      title="域邀请收件箱"
      onClose={onClose}
      footer={
        <>
          <EdButton size="sm" variant="ghost" onClick={onOpenJoinById}>
            直接输入域 ID 加入
          </EdButton>
          <EdButton size="sm" variant="primary" onClick={onClose}>完成</EdButton>
        </>
      }
    >
      <div style={{ display: "grid", gap: 14 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
          <span className={`ed-tag ${invites.length > 0 ? "ed-tag--gold" : "ed-tag--muted"}`}>
            {invites.length} 条待处理
          </span>
          <EdButton size="sm" variant="ghost" onClick={onRefresh}>
            <RefreshCw size={13} style={{ marginRight: 5, verticalAlign: "-2px" }} aria-hidden="true" />
            刷新邀请
          </EdButton>
        </div>

        {invites.length === 0 ? (
          <div className="ed-empty" style={{ padding: "44px 16px" }}>
            暂无待处理的私信域邀请
          </div>
        ) : (
          <div style={{ display: "grid", gap: 10 }}>
            {invites.map((inv) => (
              <div key={inv.code} className="ed-invite-card">
                <div style={{ display: "flex", alignItems: "center", gap: 12, minWidth: 0 }}>
                  {inv.areaAvatar && (
                    <img
                      src={inv.areaAvatar}
                      alt=""
                      style={{ width: 42, height: 42, borderRadius: 11, objectFit: "cover", flexShrink: 0 }}
                    />
                  )}
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 7, flexWrap: "wrap" }}>
                      <span style={{ fontWeight: 600, fontSize: 14.5 }}>{inv.areaName || inv.area || "待核验的域邀请"}</span>
                      {inv.channelName && <span className="ed-tag">#{inv.channelName}</span>}
                      {inv.reason && <span className="ed-tag ed-tag--err">{inv.reason}</span>}
                    </div>
                    <div
                      style={{
                        fontFamily: "var(--font-mono)",
                        fontSize: 11.5,
                        color: "var(--ink-faint)",
                        marginTop: 4,
                        wordBreak: "break-all",
                      }}
                    >
                      发送者：{inv.senderName || inv.senderId || "-"} · 邀请码：{inv.code}
                      {inv.receivedAt ? ` · ${inv.receivedAt}` : ""}
                    </div>
                  </div>
                </div>
                <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                  <EdButton size="sm" variant="primary" disabled={!inv.canAccept} onClick={() => onAccept(inv)}>
                    {inv.joined ? "已加入" : "接受"}
                  </EdButton>
                  <EdButton size="sm" variant="danger" onClick={() => onReject(inv)}>
                    拒绝
                  </EdButton>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </SlideSheet>
  );
}
