import type { AreaItem, PluginNavSeed } from "./api";

export function errorMessage(err: unknown, fallback = "操作失败"): string {
  if (err instanceof Error && err.message) return err.message;
  if (typeof err === "string" && err.trim()) return err;
  return fallback;
}

export interface ApiMessageResponse {
  ok?: boolean;
  message?: string;
  error?: string;
  errors?: string[];
}

export interface AdminAuthMeResponse {
  ok?: boolean;
  admin_base?: string;
  plugin_nav?: PluginNavSeed[];
}

export interface AdminNavResponse {
  ok?: boolean;
  plugin_nav?: PluginNavSeed[];
}

/* ============================================================================
   Config & Playing State
   ============================================================================ */

export interface GameIcon {
  game_id: number;
  name: string;
  icon_url: string;
  aliases?: string[];
}

export interface PlayingStateSnapshot {
  config: {
    default_display: string;
    default_text: string;
    default_game_id: number;
  };
  effective: {
    source: string;
    game_id: number;
    icon_url: string;
  };
  confirmed: { icon_url: string } | null;
  synced: boolean;
  sync_summary: string;
  game_icons: GameIcon[];
}

export interface PlayingStateIconProbeResponse {
  ok?: boolean;
  found?: boolean;
  name?: string;
  icon_url?: string;
  error?: string;
  restored?: boolean;
  playing_state: PlayingStateSnapshot;
}

export interface MusicAreaInfo {
  area?: string;
  default_area?: string;
  active_area?: string;
  source?: string;
  source_text?: string;
}

export interface ConfigSchemaField {
  type?: string;
  default?: string | number | boolean | null;
}

export type ConfigSchemaMap = Record<string, Record<string, ConfigSchemaField>>;

export type ConfigValuesMap = Record<string, string | number | boolean>;

export interface ConfigSectionPayload {
  web_player?: Record<string, unknown> & {
    admin_path?: string;
    admin_password_configured?: boolean;
  };
  redis?: Record<string, unknown> & {
    password_configured?: boolean;
  };
  auto_recall?: Record<string, unknown>;
  area_join_notify?: Record<string, unknown>;
  playing_state?: Record<string, unknown>;
  command_cooldown?: Record<string, unknown>;
  oopz?: Record<string, unknown> & {
    proxy?: string | boolean | null;
    login_password_configured?: boolean;
  };
  netease?: Record<string, unknown> & {
    cookie?: string;
    cookie_configured?: boolean;
  };
  music?: Record<string, unknown>;
  qq_music?: Record<string, unknown> & {
    cookie?: string;
    cookie_configured?: boolean;
  };
  bilibili_music?: Record<string, unknown> & {
    cookie?: string;
    cookie_configured?: boolean;
  };
  [section: string]: Record<string, unknown> | undefined;
}

export interface AdminConfigResponse {
  ok?: boolean;
  config?: ConfigSectionPayload;
  schema?: ConfigSchemaMap;
  runtime?: {
    music_area?: MusicAreaInfo;
    playing_state?: PlayingStateSnapshot | null;
  };
}

export interface ConfigSaveResponse extends ApiMessageResponse {
  sync_warning?: string;
  config?: ConfigSectionPayload;
}

export interface OopzLoginResponse extends ApiMessageResponse {
  credentials?: {
    person_uid?: string;
    device_id?: string;
  };
}

export interface PlatformProfile {
  user_id?: string | number;
  nickname?: string;
}

export interface PlatformAccountResponse {
  ok?: boolean;
  logged_in?: boolean;
  message?: string;
  profile?: PlatformProfile | null;
}

export interface QrStartResponse {
  ok?: boolean;
  key?: string;
  base_url?: string;
  qrimg?: string;
  qrurl?: string;
  message?: string;
}

export interface QrCheckResponse {
  ok?: boolean;
  status?: "waiting" | "scanned" | "expired" | "success" | string;
  message?: string;
  cookie?: string;
  profile?: PlatformProfile | null;
}

export interface QrState {
  img: string;
  link: string;
  status: string;
  account: string;
  accountOk: boolean;
  canSave: boolean;
  busy: boolean;
}

export interface ProxyFormState {
  mode: string;
  scheme: string;
  host: string;
  port: string;
}

export interface ConfiguredSecrets {
  admin_password: boolean;
  oopz_password: boolean;
  redis_password: boolean;
  netease_cookie: boolean;
  qq_cookie: boolean;
  bili_cookie: boolean;
}

/* ============================================================================
   Areas, Channels & Voice
   ============================================================================ */

export interface RoleItem {
  id: number | string;
  roleID?: number | string;
  name?: string;
}

export interface ChannelItem {
  id: string;
  name?: string;
  group?: string;
  type?: string;
  secret?: boolean;
}

export interface ChannelSettings {
  name?: string;
  maxMember?: number;
  textGapSecond?: number;
  articleGapSecond?: number;
  commentGapSecond?: number;
  voiceQuality?: string;
  voiceDelay?: string;
  secret?: boolean;
  hasPassword?: boolean;
  password?: string;
}

export interface EditableChannel {
  id: string;
  type: string;
  name: string;
  maxMember: number | string;
  textGapSecond: number | string;
  articleGapSecond: number | string;
  commentGapSecond: number | string;
  voiceQuality: string;
  voiceDelay: string;
  secret: boolean;
  hasPassword: boolean;
  password: string;
}

export interface VoiceChannelUser {
  uid: string;
  name: string;
  avatar?: string;
}

export interface VoiceChannelItem {
  id: string;
  name: string;
  users?: VoiceChannelUser[];
}

export interface AreaPluginSettings {
  screen_share?: {
    role_ids?: number[];
    [key: string]: unknown;
  };
  [plugin: string]: Record<string, unknown> | undefined;
}

export interface AreaConfigData {
  name?: string;
  default_channel?: string;
  auto_assign_role_id?: string;
  auto_assign_role_name?: string;
  welcome_message?: string;
  leave_message?: string;
  admin_uids?: string[];
  plugins_enabled?: string[];
  plugins_disabled?: string[];
  use_announcement_style?: boolean | null;
  plugin_settings?: AreaPluginSettings;
}

export interface AreaConfigForm {
  name: string;
  default_channel: string;
  auto_assign_role_id: string;
  auto_assign_role_name: string;
  welcome_message: string;
  leave_message: string;
  admin_uids: string;
  plugins_enabled: string;
  plugins_disabled: string;
  use_announcement_style: string;
  plugin_settings: AreaPluginSettings;
}

export interface AreaInviteItem {
  code: string;
  area: string;
  areaName?: string;
  areaAvatar?: string;
  channelName?: string;
  senderId?: string;
  senderName?: string;
  receivedAt?: string;
  reason?: string;
  canAccept?: boolean;
  joined?: boolean;
}

export interface OnlineMemberItem {
  uid: string;
  name: string;
}

export interface AreasListResponse {
  ok?: boolean;
  areas?: AreaItem[];
}

export interface AreaInvitesResponse {
  ok?: boolean;
  invites?: AreaInviteItem[];
}

export interface AreaMetaResponse {
  ok?: boolean;
  roles?: RoleItem[];
}

export interface ChannelsListResponse {
  ok?: boolean;
  channels?: ChannelItem[];
}

export interface VoiceChannelsResponse {
  ok?: boolean;
  voice_channels?: VoiceChannelItem[];
}

export interface AreaConfigResponse {
  ok?: boolean;
  config?: AreaConfigData;
}

export interface ChannelSettingsResponse {
  ok?: boolean;
  settings?: ChannelSettings;
}

export interface AccessibleMembersResponse {
  ok?: boolean;
  members?: { uid: string }[];
}

export interface OnlineMembersResponse {
  ok?: boolean;
  members?: OnlineMemberItem[];
}

export interface JoinAreaResponse {
  ok: boolean;
  area: string;
  name?: string;
  message?: string;
}

/* ============================================================================
   Articles & Comments
   ============================================================================ */

export interface ArticleChannel {
  id: string;
  name: string;
  group?: string;
  type: string;
  secret?: boolean;
}

export interface ArticleSection {
  id: number;
  name: string;
  sort?: number;
}

export interface ArticleAttachment {
  attachmentType: string;
  resource: string;
  cover?: string;
  width?: number;
  height?: number;
  duration?: number;
  size?: number;
  previewUrl?: string;
}

export interface ArticleRecord {
  articleId: string;
  areaId: string;
  channelId: string;
  sectionId: number;
  title: string;
  summary: string;
  content: string;
  cover?: { resource?: string; width?: number; height?: number } | null;
  authorUid: string;
  authorName?: string;
  authorAvatar?: string;
  isOwn?: boolean;
  canEdit?: boolean;
  likeCount: number;
  liked: boolean;
  commentCount: number;
  watchCount: number;
  isTop: boolean;
  state: string;
  publishTime: number;
  createdAt: number;
  updatedAt: number;
  showCover: boolean;
  attachments: ArticleAttachment[];
  ipAddress?: string;
}

export interface CommentRecord {
  commentId: string;
  articleId: string;
  uid: string;
  authorName?: string;
  authorAvatar?: string;
  content: string;
  imageList: { url?: string; type?: string; width?: number; height?: number }[];
  parentId?: string;
  replyId?: string;
  replyToUid?: string;
  replyToName?: string;
  likeCount: number;
  childCount: number;
  liked: boolean;
  isArticleAuthor?: boolean;
  isOwn?: boolean;
  canDelete?: boolean;
  ipAddress?: string;
  createdAt: number;
  subCursor?: number;
  subComments?: CommentRecord[];
}

export interface ArticleEditorState {
  mode: "create" | "edit";
  articleId?: string;
  title: string;
  content: string;
  sectionId: string;
  showCover: boolean;
  coverIndex: number;
  attachments: ArticleAttachment[];
}

export interface ArticlesListResponse {
  ok?: boolean;
  selfUid?: string;
  items?: ArticleRecord[];
  nextCursor?: number;
  nextCursorState?: string;
  hasMore?: boolean;
}

export interface ArticleDetailResponse {
  ok?: boolean;
  selfUid?: string;
  article?: ArticleRecord;
}

export interface ArticleSectionsResponse {
  ok?: boolean;
  sections?: ArticleSection[];
}

export interface ArticleCommentsResponse {
  ok?: boolean;
  selfUid?: string;
  items?: CommentRecord[];
  commentCount?: number;
  nextCursor?: number;
  hasMore?: boolean;
}

export interface ArticleRepliesResponse {
  ok?: boolean;
  items?: CommentRecord[];
  childCount?: number;
  nextCursor?: number;
}

export interface ArticleUploadImageResponse {
  ok?: boolean;
  attachment?: ArticleAttachment;
}

/* ============================================================================
   Members
   ============================================================================ */

export interface MemberAreaRef {
  areaId: string;
  areaName?: string;
}

export interface MemberItem {
  uid: string;
  name?: string;
  avatar?: string;
  online?: boolean;
  roleName?: string;
  playingState?: string;
  is_bot_admin?: boolean;
  areas?: MemberAreaRef[];
}

export interface BlockedMemberItem {
  uid: string;
  name?: string;
  areaId?: string;
  areaName?: string;
}

export interface MembersListResponse {
  ok?: boolean;
  members?: MemberItem[];
  total?: number;
  online?: number;
}

export interface MembersBlocksResponse {
  ok?: boolean;
  blocks?: BlockedMemberItem[];
}

export interface MemberDetailResponse {
  ok?: boolean;
  person?: {
    name?: string;
    avatar?: string;
    online?: boolean;
    pid?: string;
  };
  is_bot_admin?: boolean;
  muted?: boolean;
  mic_muted?: boolean;
  messages_7d?: number | null;
  roles?: RoleItem[];
  assignable_roles?: RoleItem[];
}

/* ============================================================================
   Music & Statistics
   ============================================================================ */

export interface SongItem {
  id?: string | number;
  index?: number;
  name?: string;
  artists?: string;
  album?: string;
  durationText?: string;
  platform?: string;
  cover?: string;
  duration?: number;
  [extra: string]: unknown;
}

export interface QueueResponse {
  ok?: boolean;
  music_area?: MusicAreaInfo;
  current?: SongItem | null;
  queue?: SongItem[];
  page?: number;
  pages?: number;
  total?: number;
}

export interface MusicSearchResponse {
  ok?: boolean;
  results?: SongItem[];
  page?: number;
  pages?: number;
  total?: number;
}

export interface MusicAddResponse {
  ok?: boolean;
  name?: string;
}

export interface TopSong {
  song_name?: string;
  artist?: string;
  play_count?: number;
  last_played_at?: string;
}

export interface StatisticsResponse {
  ok?: boolean;
  top_songs?: TopSong[];
  top_page?: number;
  top_pages?: number;
  top_total?: number;
}

export interface ClearHistoryResponse {
  ok?: boolean;
  deleted?: number;
}

/* ============================================================================
   Plugins & Plugin Pages
   ============================================================================ */

export interface LoadedPlugin {
  name: string;
  description?: string;
  version?: string;
  builtin?: boolean;
  mention_prefixes?: string[];
  slash_commands?: string[];
}

export interface PluginsListResponse {
  ok?: boolean;
  loaded?: LoadedPlugin[];
  desired_plugins?: string[];
  available?: string[];
}

export interface SchemaFieldDef {
  name?: string;
  type?: string | string[];
  title?: string;
  description?: string;
  constraint?: string;
  choices?: unknown[];
  enum?: unknown[];
  default?: unknown;
  properties?: Record<string, SchemaFieldDef>;
}

export interface PluginConfigSchema {
  properties?: Record<string, SchemaFieldDef>;
  fields?: SchemaFieldDef[];
}

export interface PluginConfigResponse {
  ok?: boolean;
  schema?: PluginConfigSchema | null;
  config?: Record<string, unknown>;
}

export interface PluginConfigSaveResponse extends ApiMessageResponse {
  reload?: string;
}

export interface KeywordRepliesResponse {
  ok?: boolean;
  keyword_replies?: Record<string, string>;
}

export interface ScheduledMessageItem {
  id: number | string;
  name: string;
  cron_hour: number;
  cron_minute: number;
  weekdays: string;
  message_text?: string;
  enabled?: boolean;
}

export interface ScheduledMessageTemplate {
  key: string;
  name: string;
  cron_hour: number;
  cron_minute: number;
  weekdays: string;
  message_text?: string;
}

export interface ReminderItem {
  id: number | string;
  user_id?: string;
  fire_at?: string;
  message_text?: string;
}

export interface ScheduledMessagesResponse {
  ok?: boolean;
  items?: ScheduledMessageItem[];
}

export interface ScheduledMessageTemplatesResponse {
  ok?: boolean;
  items?: ScheduledMessageTemplate[];
}

export interface RemindersResponse {
  ok?: boolean;
  items?: ReminderItem[];
}

export interface ScreenShareItem {
  id: string;
  channel: string;
  channel_name?: string;
  area: string;
  area_name?: string;
  presenter_uid: string;
  presenter_name?: string;
  ready_at?: number | string;
  viewer_url?: string;
}

export interface ScreenSharesResponse {
  ok?: boolean;
  shares?: ScreenShareItem[];
}

export interface MessageStatsOverviewResponse {
  ok?: boolean;
  today_messages?: number;
  week_messages?: number;
  active_users_today?: number;
}

export interface DailyStatPoint {
  date: string;
  total: number;
}

export interface MessageStatsDailyResponse {
  ok?: boolean;
  daily?: DailyStatPoint[];
}

export interface RankingItem {
  user_id?: string;
  display_name?: string;
  total: number;
}

export interface MessageStatsRankingResponse {
  ok?: boolean;
  ranking?: RankingItem[];
}

/* ============================================================================
   System & Logs
   ============================================================================ */

export interface PlayerLinkResponse {
  ok?: boolean;
  url?: string;
}

export interface LogsResponse {
  ok?: boolean;
  lines?: string[];
  logs?: string[];
}

export type SystemSnapshotResponse = Record<string, unknown>;
