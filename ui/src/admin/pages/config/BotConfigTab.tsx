import React from "react";
import { Gamepad2, Grid2X2 } from "lucide-react";
import { EdButton, EditorialSelect, HelpTip, ToggleSwitch } from "../../components/EditorialPrimitives";
import type { ConfigValuesMap, GameIcon, PlayingStateSnapshot } from "../../lib/types";
import { GameIconPickerDialog } from "./GameIconPickerDialog";

export function BotConfigTab({
  vals,
  setField,
  playingState,
  gameIcons,
  iconPreview,
  iconProbing,
  iconPickerOpen,
  setIconPickerOpen,
  onClearPlayingState,
  onSelectGameIconPreset,
  onGameIdInputChange,
  onPreviewGameIcon,
}: {
  vals: ConfigValuesMap;
  setField: (path: string, value: string | number | boolean) => void;
  playingState: PlayingStateSnapshot | null;
  gameIcons: GameIcon[];
  iconPreview: (GameIcon & { found: boolean }) | null;
  iconProbing: boolean;
  iconPickerOpen: boolean;
  setIconPickerOpen: (open: boolean) => void;
  onClearPlayingState: () => void;
  onSelectGameIconPreset: (rawVal: string) => void;
  onGameIdInputChange: (rawVal: string) => void;
  onPreviewGameIcon: () => void;
}) {
  const currentGid = Number(vals["playing_state.default_game_id"]) || 0;
  const matched = gameIcons.find((g) => g.game_id === currentGid);
  const thumbUrl =
    matched?.icon_url ||
    (iconPreview?.game_id === currentGid && iconPreview.found ? iconPreview.icon_url : "");
  const iconLabel = matched
    ? `${matched.name} #${matched.game_id}`
    : currentGid > 0
      ? `自定义编号 #${currentGid}`
      : "自动匹配 / 默认手柄";

  return (
    <>
      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 18 }}>
          <span>机器人行为</span>
        </div>
        <div className="ed-switch-row" style={{ marginBottom: 14 }}>
          <span className="ed-field__label ed-label-inline">
            <span>全局默认使用公告样式</span>
            <HelpTip
              label="全局默认使用公告样式"
              text="开启后 Bot 消息默认带公告样式（IMPORTANT），单域可在「域管理 → 域配置 → 公告样式」单独覆盖；Bot 无公告权限时建议保持关闭。"
            />
          </span>
          <ToggleSwitch
            checked={!!vals["oopz.use_announcement_style"]}
            onChange={(v) => setField("oopz.use_announcement_style", v)}
          />
        </div>
        <div className="ed-form-grid">
          <div className="ed-field" style={{ alignSelf: "end" }}>
            <div className="ed-switch-row" style={{ borderBottom: "none", padding: "7px 0" }}>
              <span className="ed-field__label">启用自动撤回</span>
              <ToggleSwitch
                checked={!!vals["auto_recall.enabled"]}
                onChange={(v) => setField("auto_recall.enabled", v)}
              />
            </div>
          </div>
          <div className="ed-field">
            <label className="ed-field__label">自动撤回延迟（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["auto_recall.delay"] ?? "")}
              onChange={(e) => setField("auto_recall.delay", e.target.value)}
            />
          </div>
          <div className="ed-field" style={{ alignSelf: "end" }}>
            <div className="ed-switch-row" style={{ borderBottom: "none", padding: "7px 0" }}>
              <span className="ed-field__label">启用区域加入通知</span>
              <ToggleSwitch
                checked={!!vals["area_join_notify.enabled"]}
                onChange={(v) => setField("area_join_notify.enabled", v)}
              />
            </div>
          </div>
          <div className="ed-field">
            <label className="ed-field__label">成员轮询间隔（秒）</label>
            <input
              className="ed-input"
              type="number"
              value={String(vals["area_join_notify.poll_interval_seconds"] ?? "")}
              onChange={(e) => setField("area_join_notify.poll_interval_seconds", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">新人自动分配身份组 ID</label>
            <input
              className="ed-input"
              value={String(vals["area_join_notify.auto_assign_role_id"] ?? "")}
              placeholder="留空不分配"
              onChange={(e) => setField("area_join_notify.auto_assign_role_id", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">按名称匹配身份组</label>
            <input
              className="ed-input"
              value={String(vals["area_join_notify.auto_assign_role_name"] ?? "")}
              placeholder="优先使用 ID"
              onChange={(e) => setField("area_join_notify.auto_assign_role_name", e.target.value)}
            />
          </div>
        </div>
      </section>

      <section className="ed-cell">
        <div
          className="ed-label"
          style={{ marginBottom: 14, display: "flex", justifyContent: "space-between", alignItems: "center" }}
        >
          <span>当前动态（正在玩 / 正在听）</span>
          <EdButton size="sm" variant="ghost" onClick={onClearPlayingState}>
            一键清空动态
          </EdButton>
        </div>
        {playingState && (
          <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 14 }}>
            {playingState.confirmed?.icon_url && (
              <img
                src={playingState.confirmed.icon_url}
                alt=""
                style={{ width: 28, height: 28, borderRadius: 6, objectFit: "cover", flexShrink: 0 }}
              />
            )}
            <div className="ed-mono-sub">
              {playingState.sync_summary}
              {playingState.synced && playingState.effective.source === "music" && "（放歌自动同步中）"}
            </div>
          </div>
        )}
        <div className="ed-switch-row">
          <span className="ed-field__label">启用 Bot 当前动态</span>
          <ToggleSwitch
            checked={!!vals["playing_state.enabled"]}
            onChange={(v) => setField("playing_state.enabled", v)}
          />
        </div>
        <div className="ed-switch-row" style={{ marginBottom: 14 }}>
          <span className="ed-field__label">放歌时自动同步当前歌曲</span>
          <ToggleSwitch
            checked={!!vals["playing_state.sync_music"]}
            onChange={(v) => setField("playing_state.sync_music", v)}
          />
        </div>
        <div className="ed-form-grid">
          <div className="ed-field">
            <label className="ed-field__label">空闲默认动态类型</label>
            <EditorialSelect
              value={String(vals["playing_state.default_display"] ?? "")}
              onChange={(v) => setField("playing_state.default_display", v)}
              options={[
                { value: "", label: "不显示" },
                { value: "GAME", label: "正在玩（自定义动态）" },
                { value: "MUSIC", label: "正在听（音乐动态）" },
              ]}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">默认音乐软件名</label>
            <input
              className="ed-input"
              maxLength={32}
              value={String(vals["playing_state.default_music_app"] ?? "")}
              placeholder="网易云音乐 / QQ音乐 / 酷狗音乐 或自定义"
              onChange={(e) => setField("playing_state.default_music_app", e.target.value)}
            />
          </div>
          <div className="ed-field ed-field--wide">
            <label className="ed-field__label">空闲默认动态文案</label>
            <input
              className="ed-input"
              maxLength={64}
              value={String(vals["playing_state.default_text"] ?? "")}
              placeholder={
                String(vals["playing_state.default_display"] ?? "") === "MUSIC"
                  ? "歌名（留空则显示「正在听歌中」）"
                  : "任意自定义文案（如：24小时点歌中），可配下方借用的官方游戏图标"
              }
              onChange={(e) => setField("playing_state.default_text", e.target.value)}
            />
          </div>
          <div className="ed-field">
            <label className="ed-field__label">借用官方游戏图标（可视化选择）</label>
            <button
              type="button"
              className="ed-icon-trigger"
              onClick={() => setIconPickerOpen(true)}
            >
              <span className="ed-icon-trigger__thumb">
                {thumbUrl ? (
                  <img src={thumbUrl} alt="" width={28} height={28} />
                ) : (
                  <Gamepad2 size={16} aria-hidden="true" />
                )}
              </span>
              <span className="ed-icon-trigger__label">{iconLabel}</span>
              <span className="ed-icon-trigger__action">
                <Grid2X2 size={13} aria-hidden="true" />
                <span>选择图标 ({gameIcons.length})</span>
              </span>
            </button>
          </div>
          <div className="ed-field">
            <label className="ed-field__label">自定义游戏图标 ID（0 = 自动/无）</label>
            <div className="ed-secret-row">
              <input
                className="ed-input"
                type="number"
                min={0}
                max={999999}
                value={String(vals["playing_state.default_game_id"] ?? 0)}
                onChange={(e) => onGameIdInputChange(e.target.value)}
              />
              <EdButton size="sm" variant="ghost" onClick={onPreviewGameIcon} disabled={iconProbing}>
                {iconProbing ? "探测中..." : "预览图标"}
              </EdButton>
            </div>
          </div>
          {iconPreview && (
            <div className="ed-field ed-field--wide" style={{ display: "flex", alignItems: "center", gap: 12 }}>
              {iconPreview.icon_url ? (
                <img
                  src={iconPreview.icon_url}
                  alt=""
                  style={{ width: 40, height: 40, borderRadius: 8, objectFit: "cover", flexShrink: 0 }}
                />
              ) : null}
              <div className="ed-mono-sub">
                {iconPreview.found
                  ? `图标预览：${iconPreview.name ? `${iconPreview.name} ` : ""}#${iconPreview.game_id}（搭配上方任意自定义文案生效）`
                  : `编号 #${iconPreview.game_id} 未找到官方游戏图标`}
              </div>
            </div>
          )}
        </div>
        <GameIconPickerDialog
          open={iconPickerOpen}
          icons={gameIcons}
          selectedId={currentGid}
          onSelect={(gid) => onSelectGameIconPreset(String(gid))}
          onClose={() => setIconPickerOpen(false)}
        />
      </section>

      <section className="ed-cell">
        <div className="ed-label" style={{ marginBottom: 14 }}>
          <span>命令冷却</span>
        </div>
        <div className="ed-switch-row">
          <span className="ed-field__label">启用命令冷却</span>
          <ToggleSwitch
            checked={!!vals["command_cooldown.enabled"]}
            onChange={(v) => setField("command_cooldown.enabled", v)}
          />
        </div>
        <div className="ed-switch-row">
          <span className="ed-field__label">管理员免冷却</span>
          <ToggleSwitch
            checked={!!vals["command_cooldown.exempt_admins"]}
            onChange={(v) => setField("command_cooldown.exempt_admins", v)}
          />
        </div>
        <div className="ed-field" style={{ marginTop: 14, maxWidth: 280 }}>
          <label className="ed-field__label">默认冷却时间（秒）</label>
          <input
            className="ed-input"
            type="number"
            min={0}
            max={300}
            value={String(vals["command_cooldown.default_seconds"] ?? "")}
            onChange={(e) => setField("command_cooldown.default_seconds", e.target.value)}
          />
        </div>
      </section>
    </>
  );
}
