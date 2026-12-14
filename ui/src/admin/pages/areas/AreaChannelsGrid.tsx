import React from "react";
import { EdButton } from "../../components/EditorialPrimitives";
import type { ChannelItem, VoiceChannelItem } from "../../lib/types";

export interface DispatchTarget {
  uid: string;
  name: string;
  from: string;
  to: string;
}

export function AreaChannelsGrid({
  channels,
  voiceChannels,
  onOpenCreateChannel,
  onBrowseArticles,
  onEditChannel,
  onDeleteChannel,
  onDispatchUser,
}: {
  channels: ChannelItem[];
  voiceChannels: VoiceChannelItem[];
  onOpenCreateChannel: () => void;
  onBrowseArticles: (channelId: string) => void;
  onEditChannel: (ch: ChannelItem) => void;
  onDeleteChannel: (ch: ChannelItem) => void;
  onDispatchUser: (target: DispatchTarget) => void;
}) {
  return (
    <div className="ed-grid ed-grid--2" style={{ flex: 1 }}>
      <section className="ed-cell ed-cell--flush">
        <div className="ed-cell-head">
          <div className="ed-label"><span>频道列表</span></div>
          <EdButton size="sm" variant="primary" onClick={onOpenCreateChannel}>创建频道</EdButton>
        </div>
        <div className="ed-table-wrap">
          <table className="ed-table">
            <thead>
              <tr>
                <th style={{ width: "42%" }}>频道</th>
                <th style={{ width: "18%" }}>类型</th>
                <th style={{ width: "40%" }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {channels.length === 0 ? (
                <tr><td colSpan={3} className="ed-empty">暂无频道</td></tr>
              ) : (
                channels.map((ch) => {
                  const chType = String(ch.type || "").toUpperCase();
                  const isVoice = ["VOICE", "AUDIO"].includes(chType);
                  const isArticle = chType === "ARTICLE";
                  const tagClass = isVoice ? "ed-tag--gold" : isArticle ? "" : "ed-tag--ok";
                  const tagLabel = isVoice ? "语音" : isArticle ? "帖子" : "文字";
                  return (
                    <tr key={ch.id}>
                      <td>
                        <div style={{ color: "var(--ink)", fontWeight: 500 }}>{ch.name}</div>
                        <div style={{ fontFamily: "var(--font-mono)", fontSize: 11, color: "var(--ink-faint)" }}>{ch.id}</div>
                      </td>
                      <td>
                        <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                          <span className={`ed-tag ${tagClass}`}>{tagLabel}</span>
                          {ch.secret && <span className="ed-tag ed-tag--err">私密</span>}
                        </div>
                      </td>
                      <td>
                        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                          {isArticle && (
                            <EdButton size="sm" variant="primary" onClick={() => onBrowseArticles(ch.id)}>
                              浏览帖子
                            </EdButton>
                          )}
                          <EdButton size="sm" variant="ghost" onClick={() => onEditChannel(ch)}>编辑</EdButton>
                          <EdButton size="sm" variant="danger" onClick={() => onDeleteChannel(ch)}>删除</EdButton>
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="ed-cell ed-cell--flush">
        <div className="ed-cell-head">
          <div className="ed-label"><span>语音频道监控</span></div>
        </div>
        {voiceChannels.length === 0 ? (
          <div className="ed-empty">暂无语音频道</div>
        ) : (
          voiceChannels.map((vc) => (
            <div key={vc.id} style={{ padding: "16px 22px", borderBottom: "1px solid var(--rule)" }}>
              <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 10 }}>
                <strong style={{ fontSize: 14 }}>{vc.name}</strong>
                <span className="ed-tag">{(vc.users || []).length} 人</span>
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                {(vc.users || []).length === 0 ? (
                  <span style={{ fontSize: 12, color: "var(--ink-faint)" }}>空闲</span>
                ) : (
                  (vc.users || []).map((u) => (
                    <div
                      key={u.uid}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 8,
                        padding: "5px 10px",
                        borderRadius: 999,
                        border: "1px solid var(--rule)",
                        background: "rgba(255,255,255,0.04)",
                      }}
                    >
                      {u.avatar && (
                        <img
                          src={u.avatar}
                          alt=""
                          style={{ width: 24, height: 24, borderRadius: "50%", objectFit: "cover" }}
                        />
                      )}
                      <span style={{ fontSize: 12.5 }}>{u.name}</span>
                      <EdButton
                        size="sm"
                        variant="primary"
                        onClick={() => {
                          const target = voiceChannels.find((x) => x.id !== vc.id)?.id || "";
                          onDispatchUser({ uid: u.uid, name: u.name, from: vc.id, to: target });
                        }}
                      >
                        调度
                      </EdButton>
                    </div>
                  ))
                )}
              </div>
            </div>
          ))
        )}
      </section>
    </div>
  );
}
