import React from "react";
import { EdButton, EditorialSelect } from "../../components/EditorialPrimitives";
import type { AreaConfigForm, ChannelItem, RoleItem } from "../../lib/types";

export function AreaConfigCard({
  ac,
  setAc,
  channels,
  roles,
  channelsReady = true,
  rolesReady = true,
  showScreenShare,
  canSave = true,
  configError = "",
  onRetryLoad,
  onSave,
  onDelete,
}: {
  ac: AreaConfigForm;
  setAc: React.Dispatch<React.SetStateAction<AreaConfigForm>>;
  channels: ChannelItem[];
  roles: RoleItem[];
  channelsReady?: boolean;
  rolesReady?: boolean;
  showScreenShare: boolean;
  canSave?: boolean;
  configError?: string;
  onRetryLoad?: () => void;
  onSave: () => void;
  onDelete: () => void;
}) {
  const currentRoleIds: number[] = Array.isArray(ac.plugin_settings?.screen_share?.role_ids)
    ? ac.plugin_settings.screen_share.role_ids.map(Number)
    : [];

  return (
    <section className="ed-cell">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 18 }}>
        <div className="ed-label"><span>域配置</span></div>
        <div style={{ display: "flex", gap: 8 }}>
          <EdButton size="sm" variant="primary" disabled={!canSave} onClick={onSave}>保存配置</EdButton>
          <EdButton size="sm" variant="danger" onClick={onDelete}>删除配置</EdButton>
        </div>
      </div>
      {configError && (
        <div
          className="ed-mono-sub"
          style={{
            marginBottom: 16,
            padding: "10px 12px",
            borderRadius: 6,
            border: "1px solid var(--ed-danger, #dc2626)",
            background: "rgba(220, 38, 38, 0.08)",
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 12,
          }}
        >
          <span>域配置读取失败（{configError}），已保留上次成功加载的配置供查看，重新读取成功前无法保存。</span>
          {onRetryLoad && (
            <EdButton size="sm" variant="ghost" onClick={onRetryLoad}>重新读取</EdButton>
          )}
        </div>
      )}
      <fieldset
        disabled={!canSave}
        style={{ border: 0, margin: 0, padding: 0, minWidth: 0, opacity: canSave ? 1 : 0.72 }}
      >
      <div className="ed-form-grid">
        <div className="ed-field">
          <label className="ed-field__label">域名称</label>
          <input
            className="ed-input"
            value={ac.name}
            onChange={(e) => setAc({ ...ac, name: e.target.value })}
            placeholder="仅日志显示"
          />
        </div>
        <div className="ed-field">
          <label className="ed-field__label">公告样式</label>
          <EditorialSelect
            value={ac.use_announcement_style}
            onChange={(v) => setAc({ ...ac, use_announcement_style: v })}
            options={[
              { value: "", label: "跟随全局默认" },
              { value: "true", label: "强制开启" },
              { value: "false", label: "强制关闭" },
            ]}
          />
        </div>
        <div className="ed-field">
          <label className="ed-field__label">默认频道</label>
          <EditorialSelect
            value={ac.default_channel}
            disabled={!canSave || !channelsReady}
            placeholder={channelsReady ? "请选择" : "加载频道中..."}
            onChange={(v) => setAc({ ...ac, default_channel: v })}
            options={
              channelsReady
                ? [
                    { value: "", label: "不设置" },
                    ...channels.map((ch) => ({ value: ch.id, label: `${ch.name || ch.id}`, group: ch.group || "未分组" })),
                  ]
                : [
                    { value: ac.default_channel, label: ac.default_channel ? `加载频道中... (${ac.default_channel})` : "加载频道中..." },
                  ]
            }
          />
        </div>
        <div className="ed-field">
          <label className="ed-field__label">自动分配身份组</label>
          <EditorialSelect
            value={ac.auto_assign_role_id || (ac.auto_assign_role_name ? "__by_name__" : "")}
            disabled={!canSave || !rolesReady}
            placeholder={rolesReady ? "请选择" : "加载身份组中..."}
            onChange={(v) => {
              if (v === "__by_name__") return;
              const hit = roles.find((r) => String(r.id) === v);
              setAc({ ...ac, auto_assign_role_id: v, auto_assign_role_name: hit?.name || "" });
            }}
            options={
              rolesReady
                ? [
                    { value: "", label: "继承全局" },
                    ...(!ac.auto_assign_role_id && ac.auto_assign_role_name
                      ? [{ value: "__by_name__", label: `按名称匹配：${ac.auto_assign_role_name}` }]
                      : []),
                    ...roles.map((r) => ({ value: String(r.id), label: `${r.name || r.id} (${r.id})` })),
                  ]
                : [
                    {
                      value: ac.auto_assign_role_id || (ac.auto_assign_role_name ? "__by_name__" : ""),
                      label: "加载身份组中...",
                    },
                  ]
            }
          />
        </div>
        {showScreenShare && (
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">允许发起屏幕共享的身份组</label>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
              {!rolesReady ? (
                <span className="ed-mono-sub">加载身份组中...</span>
              ) : (
                roles.map((r) => {
                  const rid = Number(r.id);
                  const checked = currentRoleIds.includes(rid);
                  return (
                    <EdButton
                      key={rid}
                      size="sm"
                      variant={checked ? "primary" : "ghost"}
                      onClick={() => {
                        const next = checked
                          ? currentRoleIds.filter((x) => x !== rid)
                          : [...currentRoleIds, rid];
                        setAc({
                          ...ac,
                          plugin_settings: {
                            ...ac.plugin_settings,
                            screen_share: {
                              ...(ac.plugin_settings?.screen_share || {}),
                              role_ids: next,
                            },
                          },
                        });
                      }}
                    >
                      {r.name || rid}
                    </EdButton>
                  );
                })
              )}
            </div>
          </div>
        )}
        <div className="ed-field ed-field--wide">
          <label className="ed-field__label">入域欢迎消息</label>
          <input
            className="ed-input"
            value={ac.welcome_message}
            onChange={(e) => setAc({ ...ac, welcome_message: e.target.value })}
            placeholder="留空继承全局"
          />
        </div>
        <div className="ed-field ed-field--wide">
          <label className="ed-field__label">退域消息</label>
          <input
            className="ed-input"
            value={ac.leave_message}
            onChange={(e) => setAc({ ...ac, leave_message: e.target.value })}
            placeholder="留空继承全局"
          />
        </div>
        <div className="ed-field ed-field--wide">
          <label className="ed-field__label">管理员 UID（逗号分隔）</label>
          <input
            className="ed-input"
            value={ac.admin_uids}
            onChange={(e) => setAc({ ...ac, admin_uids: e.target.value })}
          />
        </div>
        <div className="ed-field">
          <label className="ed-field__label">启用插件（空=全部）</label>
          <input
            className="ed-input"
            value={ac.plugins_enabled}
            onChange={(e) => setAc({ ...ac, plugins_enabled: e.target.value })}
          />
        </div>
        <div className="ed-field">
          <label className="ed-field__label">禁用插件</label>
          <input
            className="ed-input"
            value={ac.plugins_disabled}
            onChange={(e) => setAc({ ...ac, plugins_disabled: e.target.value })}
          />
        </div>
      </div>
      </fieldset>
    </section>
  );
}
