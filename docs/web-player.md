# Web 播放器说明

Web 播放器是一个独立的歌词与播放控制页面，与 Bot 播放状态通过 Redis 同步，支持歌词滚动、播放队列、喜欢列表、搜索点歌、暂停/切歌/音量等。

---

## 功能概览

| 功能 | 说明 |
|------|------|
| **沉浸舞台** | 基于封面提取动态流动氛围背景、黑胶唱盘与 3D 视差封套，进度与状态与 Bot 实时同步 |
| **歌词** | 无边框大字滚动歌词与翻译，支持**点击歌词跳转进度**、手动滚动暂缓跟随与时间偏移微调 |
| **播放队列** | 侧滑毛玻璃队列抽屉（快捷键 `Q`），支持置顶、删除与清空；有待播曲目时右下角展示「即将播放」提示 |
| **喜欢列表** | 分页浏览网易云喜欢列表（快捷键 `L`）；支持**全量搜索**与手动刷新缓存 |
| **搜索点歌** | 关键词搜索歌曲（快捷键 `/` 或 `Ctrl+K`），一键加入队列 |
| **控制与音量** | 支持桌面与触屏拖拽进度条/音量条，支持循环模式切换与快捷键（`Space` 暂停/继续、`→` 切歌），音量自动记忆 |

---

## 歌词与实时状态同步

- **SSE 实时推送 + 本地插值**：前端优先通过 `EventSource('/api/stream')` 订阅播放状态、队列与音量变更，断线时指数退避重连并自动降级为 3 秒轮询；歌词高亮按约 120ms 间隔用本地时间插值，页面切到后台时自动暂缓并在切回后立即同步。
- **点击跳转与手动偏移**：点击任意歌词行可直接跳转到对应时间点；点击右上角「同步」可设置歌词整体提前/延后（`-1s`、`-0.5s`、`+0.5s`、`+1s`、重置），偏移写入 `localStorage`（键 `lyricOffset`），刷新后保留。

---

## 音量记忆

- 调节音量后会写入 `localStorage`（键 `webVolume`）。
- 再次打开或刷新页面时，会优先用本地保存的音量更新界面并下发到 Bot，与上次使用保持一致。

---

## 喜欢列表搜索

- 在「喜欢的音乐」弹层中的搜索框输入关键词，会在**全部喜欢**中搜索（不限于当前页）。
- 后端会拉取全部喜欢歌曲详情，按歌名、歌手、专辑过滤后再分页返回；分页为「搜索结果」的分页。
- 清空搜索框即恢复为普通分页浏览全部喜欢。

---

## 配置

在 `config/settings.yaml` 的 `web_player` 段中设置：

| 配置项 | 说明 |
|--------|------|
| `host` | 监听地址，默认 `0.0.0.0` |
| `port` | 监听端口，默认 `8080` |
| `url` | 对外展示的访问地址，留空则自动检测；使用 Nginx 反代时填写对外域名，如 `https://your-domain.com` |
| `token_ttl_seconds` | Web 随机访问令牌有效期（秒），`0` 表示不过期（不建议） |
| `cookie_max_age_seconds` | 浏览器 cookie 有效期（秒）；未配置时默认与 `token_ttl_seconds` 一致 |
| `cookie_secure` | 仅在 HTTPS 下发送 cookie（使用 Nginx + SSL 时设为 `true`） |
| `send_link_enabled` | 是否在点歌通知中发送播放器链接（默认 `true`） |
| `link_idle_release_seconds` | 播放列表空闲超时后释放随机访问链接（秒，`0` 表示不释放） |
| `admin_enabled` | 是否启用管理后台（访问 `/admin`） |
| `admin_password` | 管理后台登录密码 |
| `admin_session_ttl_seconds` | 后台会话有效期（秒） |
| `admin_cookie_secure` | 后台 cookie 是否仅 HTTPS 发送（使用 Nginx + SSL 时设为 `true`） |
| `trusted_proxy_cidrs` | 允许提供转发头的 TCP 代理网段；默认仅信任 IPv4/IPv6 回环 |

> **注意**：长期配置只认 `config/settings.yaml`。管理后台(`/admin` -> 配置)保存时会原子写回 `config/settings.yaml`，并同步更新当前进程，不需要重启。
> 旧项 `trust_proxy_header` 已移除；配置中仍存在时程序会拒绝启动并给出迁移提示。

---

## Nginx 反向代理

项目分别提供裸机配置 `nginx/nginx.conf` 和 Compose 配置
`nginx/nginx.docker.conf`。两者都通过 Nginx 统一提供 HTTPS (443)，并将
HTTP (80) 自动 301 重定向到 HTTPS。Compose 会固定 Nginx 网络地址并自动
把对应 CIDR 注入 Bot。

### 路由规则

| 路径 | 处理方式 |
|------|----------|
| `/` | 转发到 Bot Web 播放器与屏幕共享页面 (`bot:8080`) |
| `= /api/stream` | 播放器 SSE 实时流，显式关闭 `proxy_buffering` / `proxy_cache` 并延长读超时 |
| `/admin`、`/admin/*`、`/admin-assets/bundle/*` | 公网播放器入口默认返回 `404`，避免通过播放器链接发现后台 |
| `/admin/api/overview/stream` | 在独立的管理后台子域名（见 Nginx 配置中的注释模板）内禁用缓冲以保证 SSE 实时推送 |

> 网易云音乐 API (`netease-api:3000`) 仅供 Bot 在内部网络访问，不通过 Nginx 暴露到公网。管理后台默认不从公网播放器域名暴露，建议通过 SSH 隧道（裸机 `ssh -L 18080:127.0.0.1:8080 user@server`，Compose 可给 `bot` 增加 `127.0.0.1:18080:8080`）或启用配置中的独立隐藏子域名访问。若不使用 Nginx（如单端口直出或云平台单入口），可在 `web_player.admin_path`（或环境变量 `BOT_WEB_ADMIN_PATH`）设置自定义随机路径前缀（如 `/ops-9f3k2m`），应用层会自动拦截原 `/admin` 并返回 `404`。管理后台会话 Cookie 作用域会自动限定为当前 `admin_path`。

### SSL 证书

将证书文件放到 `nginx/ssl/` 目录（已被 `.gitignore` 忽略）：

```
nginx/ssl/cert.pem   # 证书（含完整链）
nginx/ssl/key.pem    # 私钥
```

### 启用 HTTPS 后的配置变更

在 `config/settings.yaml` 或管理后台中设置：

- `web_player.url` = `"https://your-domain.com"`
- `web_player.cookie_secure` = `true`
- `web_player.admin_cookie_secure` = `true`

---

## HTTP API

以下为 Web 播放器服务提供的接口，根路径为 `http://<host>:<port>`。

播放器接口在 `src/interfaces/web/web_player.py`，共享对象和状态推送在 `src/interfaces/web/runtime.py`，后台接口在 `src/interfaces/web/admin/`，配置读写和热更新在 `src/interfaces/web/web_player_config.py`。

### 播放状态与实时流

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/stream` | SSE 实时状态流（`text/event-stream`），推送 `event: state` 与 `event: unauthorized` |
| GET | `/api/status` | 当前播放状态：`playing`、`paused`、歌曲信息、`progress`（秒）、`duration`、`volume` 等 |

无播放时返回 `{"playing": false}`。
说明：`/api/*` 需先通过 Bot 发送的随机链接进入页面（服务端会下发访问 cookie），否则返回 403。

---

### 歌词

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/lyric?id=<song_id>&platform=<platform>` | 获取指定平台歌曲的歌词与翻译歌词（LRC），返回 `lyric`、`tlyric` |

---

### 队列

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/queue` | 播放队列，返回 `queue` 数组，每项含 `id`、`name`、`artists`、`cover`、`durationText`、`item_token` |
| POST | `/api/queue/action` | 队列操作。Body: `{"action":"remove"|"top","index":<0-based>,"item_token":"<必填条目指纹>"}`（必须携带 `/api/queue` 返回的 `item_token`，队列变动时返回 `code: "queue_changed"`） |

---

### 喜欢列表

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/liked?page=<n>&limit=<n>[&keyword=<kw>]` | 喜欢的音乐。`page`、`limit` 分页；可选 `keyword` 时在**全部喜欢**中搜索后分页返回 |
| POST | `/api/liked/refresh` | 刷新喜欢列表缓存（清空后下次请求重新拉取） |

---

### 搜索与点歌

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/search?keyword=<kw>&limit=<n>` | 搜索歌曲，返回 `results` 数组 |
| POST | `/api/add` | 添加歌曲到队列。Body: `{"id", "name", "artists", "album", "cover", "duration", "durationText"}` |

---

### 播放控制

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/control` | 控制播放。Body: `{"action":"next"|"clear"|"stop"|"pause"|"resume"}`、`{"action":"seek","time":<秒>}`、`{"action":"volume","value":<0-100>}` 或 `{"action":"mode","value":"list"|"single"|"shuffle"|"stop"}` |

---

### 页面

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/w/{token}` | 返回 Web 播放器前端页面（需使用 Bot 发送的随机链接） |
| GET | `/admin` | 管理后台首页（分页面入口） |
| GET | `/admin/music` | 音乐管理页 |
| GET | `/admin/config` | 配置中心页 |
| GET | `/admin/screen-share` | 屏幕共享管理页，可观看或结束指定会话 |
| GET | `/admin/stats` | 统计页 |
| GET | `/admin/activity` | 活跃统计页（`stats` 插件） |
| GET | `/admin/scheduler` | 定时任务管理页（`scheduler` 插件） |
| GET | `/admin/keyword-reply` | 关键词自动回复编辑页（`keyword_reply` 插件） |
| GET | `/admin/members` | 成员管理页 |
| GET | `/admin/areas` | 域配置管理页 |
| GET | `/admin/plugins` | 插件管理页 |
| GET | `/admin/system` | 系统页 |

---

## 管理后台 API（`/admin/api/*`）

> 说明：需先通过 `POST /admin/api/login` 登录，接口会使用 HttpOnly cookie 维护会话。

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/admin/api/login` | 登录。Body: `{"password":"..."}` |
| POST | `/admin/api/logout` | 退出登录 |
| GET | `/admin/api/me` | 当前登录状态（含 `admin_base` 与 `plugin_nav`） |
| GET | `/admin/api/nav` | 当前已加载插件的管理后台导航项（JSON） |
| GET | `/admin/api/overview` | 运行概览（Redis、队列、播放状态、统计摘要） |
| GET | `/admin/api/statistics?days=7&top_page=1&top_page_size=10` | 统计详情（近 N 天、Top 歌曲〔基于 play_history 聚合〕、最近歌曲） |
| GET | `/admin/api/logs?tail=200&level=important` | 读取日志尾部；`level` 支持 `important`（默认，过滤 DEBUG 与底层库噪声）、`warn`（仅警告与错误）、`all`（全部原始日志） |
| GET | `/admin/api/config` | 获取后台可编辑配置快照 |
| POST | `/admin/api/config` | 原子写入 `config/settings.yaml` 并立即更新当前进程。Body: `{"updates": {...}, "persist": true}` |
| POST | `/admin/api/config/reset` | 从 `config/settings.yaml` 重新加载配置并立即生效 |
| POST | `/admin/api/control` | 播放控制（同 `/api/control`） |
| POST | `/admin/api/queue/clear` | 清空播放队列 |
| GET | `/admin/api/queue?page=1&page_size=10` | 获取分页队列详情（含索引） |
| POST | `/admin/api/queue/action` | 队列操作（`top/remove`） |
| GET | `/admin/api/player/link` | 获取当前播放器访问链接 |
| POST | `/admin/api/player/link/rotate` | 重置播放器访问链接 |
| GET | `/admin/api/search?keyword=xxx&page=1&page_size=10` | 后台歌曲搜索（分页） |
| POST | `/admin/api/add` | 后台添加歌曲到队列 |
| GET | `/admin/api/system` | 系统信息（Python、Redis、DB、日志大小） |
| POST | `/admin/api/statistics/clear_history` | 清空播放历史记录 |
| POST | `/admin/api/liked/refresh` | 刷新喜欢列表缓存 |
| GET | `/admin/api/scheduled-messages` | 获取所有定时消息 |
| POST | `/admin/api/scheduled-messages` | 创建定时消息。Body: `{"name":"...","cron_hour":8,"cron_minute":0,"weekdays":"0,1,2,3,4,5,6","channel_id":"...","area_id":"...","message_text":"..."}` |
| PUT | `/admin/api/scheduled-messages/{id}` | 更新定时消息 |
| DELETE | `/admin/api/scheduled-messages/{id}` | 删除定时消息 |
| POST | `/admin/api/scheduled-messages/{id}/toggle` | 启用/禁用定时消息 |
| GET | `/admin/api/message-stats/daily?days=14` | 频道每日消息量（折线图数据） |
| GET | `/admin/api/message-stats/ranking?days=7&limit=10&area_id=` | 用户活跃排行（柱状图数据） |
| GET | `/admin/api/message-stats/overview` | 消息统计概览（今日消息数、本周消息数、今日活跃用户） |
| GET | `/admin/api/reminders` | 查看所有待执行提醒 |
| GET | `/admin/api/keyword-replies` | 当前生效的关键词回复；保存走 `/admin/api/plugins/keyword_reply/config` |
| GET | `/admin/api/scheduled-message-templates` | 获取内置定时消息模板列表 |
| POST | `/admin/api/scheduled-message-templates/{template_key}/apply` | 套用模板创建定时消息 |

### 插件管理与云端市场

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/admin/api/plugins` | 已加载 / 已安装插件列表（区分云端/本地与目录路径） |
| GET | `/admin/api/plugins/market` | 聚合多源云端插件目录（支持 `refresh=1`、`source`、`q`） |
| GET / POST | `/admin/api/plugins/market/settings` | 读取或保存多仓库源、代理、GitHub 加速镜像与插件目录配置 |
| POST | `/admin/api/plugins/market/install` | 从云端下载校验并安装插件（自动尝试启用） |
| POST | `/admin/api/plugins/market/update` | 传 `{"all":true}`，按各插件的安装来源批量升级 |
| POST | `/admin/api/plugins/{name}/update` | 传 `{}` 从安装源热升级，传 `source_id` 指定仓库。仅安装更高版本，加载失败时回滚 |
| POST | `/admin/api/plugins/{name}/remove` | 卸载并删除插件目录（`purge_config=true` 时同步清理配置） |
| GET | `/admin/api/plugins/{name}/ui/{path}` | 托管已安装插件的动态后台前端 ESM 模块 |
| POST | `/admin/api/plugins/{name}/load` | 动态启用插件 |
| POST | `/admin/api/plugins/{name}/unload` | 动态停用插件 |
| POST | `/admin/api/plugins/{name}/reload-config` | 热重载插件配置 |
| GET | `/admin/api/plugins/{name}/config` | 获取插件配置与动态生成的表单 Schema |
| POST | `/admin/api/plugins/{name}/config` | 校验并原子写入插件配置（已加载插件会先按配置规范校验再热重载） |

批量升级每次读取各启用仓库的索引一次。`checked` 是能在安装源中核对版本的插件数，`updatable` 是其中有更高版本的数量，`updated` 是实际完成升级的数量。`failed` 统计检查或升级失败的插件。部分仓库不可用时，其余插件继续处理。HTTP 200 的响应仍包含 `ok`、逐项处理结果 `results` 和仓库错误 `source_errors`，调用方可以据此展示部分成功的结果。

### 频道管理

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/admin/api/channels?area=` | 获取指定域的频道列表（含分组） |
| POST | `/admin/api/channels/create` | 创建频道 |
| PUT | `/admin/api/channels/{channel_id}` | 修改频道（名称等） |
| DELETE | `/admin/api/channels/{channel_id}` | 删除频道 |
| GET | `/admin/api/channels/{channel_id}/settings` | 获取频道设置（权限、私密等） |
| POST | `/admin/api/channels/{channel_id}/settings` | 编辑频道设置 |
| GET | `/admin/api/channels/{channel_id}/accessible-members` | 私密频道可访问成员 |
| GET | `/admin/api/online-members?area=` | 域在线成员 |
| GET | `/admin/api/voice-channels?area=` | 语音频道在线成员 |
| POST | `/admin/api/voice-channels/dispatch` | 将用户调度（拖拽）到其他语音频道 |

> 语音调度请求体：`{"area": "域ID", "target": "用户UID", "to_channel": "目标语音频道ID", "from_channel": "源语音频道ID(可选)"}`。
> `from_channel` 留空时后端会自动探测用户当前所在语音频道；底层调用 `PUT /client/v1/area/v1/member/v1/dragInto`。
> 在「域管理 → 语音频道监控」中，存在多个语音频道时每位在线成员旁会出现「调度」按钮。

### 域配置 / Bot 管理员

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/admin/api/areas/{area_id}/meta` | 域元信息（频道、身份组等） |
| GET | `/admin/api/area-configs` | 多域独立配置列表 |
| GET | `/admin/api/area-configs/{area_id}` | 获取某域配置 |
| POST | `/admin/api/area-configs/{area_id}` | 写入某域配置 |
| DELETE | `/admin/api/area-configs/{area_id}` | 删除某域配置 |
| GET | `/admin/api/area-invites` | 获取私信收到的待审批域邀请列表（常驻展示于「域管理」页） |
| POST | `/admin/api/area-invites/accept` | 接受指定域邀请并让 Bot 加入该域。Body: `{"code":"..."}` |
| POST | `/admin/api/area-invites/reject` | 拒绝指定域邀请。Body: `{"code":"..."}` |
| GET | `/admin/api/bot-admins` | Bot 管理员（`ADMIN_UIDS`）列表 |
| POST | `/admin/api/bot-admins` | 新增 Bot 管理员 |
| DELETE | `/admin/api/bot-admins/{uid}` | 移除 Bot 管理员 |

### 屏幕共享管理

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/admin/api/screen-shares` | 列出活动共享、发起者、域/频道和临时观看链接 |
| POST | `/admin/api/screen-shares/{session_id}/stop` | 结束指定共享，使观看链接失效并在原频道通知 |

### 第三方账号登录

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/admin/api/oopz/login` | 用账号密码登录 Oopz 并写回凭据 |
| POST | `/admin/api/netease/login/qr` | 获取网易云登录二维码 |
| POST | `/admin/api/netease/login/qr/check` | 轮询网易云扫码状态 |
| GET | `/admin/api/netease/account` | 查看网易云登录账号 |
| POST | `/admin/api/bilibili/login/qr` | 获取 B 站登录二维码 |
| POST | `/admin/api/bilibili/login/qr/check` | 轮询 B 站扫码状态 |
| GET | `/admin/api/bilibili/account` | 查看 B 站登录账号 |

> 成员管理相关接口（`/admin/api/areas`、`/admin/api/members/*`、`/admin/api/send-message`、`/admin/api/send-announcement` 等）见 [命令文档 - 管理后台 API](commands.md#管理后台-api)。

`/admin/api/config` 当前支持核心配置分组：`web_player`、`auto_recall`、`area_join_notify`、`playing_state`、`oopz`、`netease`、`redis`、`music`、`command_cooldown`、`qq_music`、`bilibili_music`。管理后台会通过 `/admin/api/nav` 按已加载插件动态联动导航与域管理项；屏幕共享、统计、关键词回复与定时任务的配置均由对应插件的 `config/plugins/<插件名>/config.json` 独立管理。

---

## 模块说明与前端构建

| 路径 | 职责 |
|------|------|
| `src/interfaces/web/runtime.py` | 集中管理 Web 用到的共享对象（音乐模块、插件、Redis）和播放器实时推送 |
| `src/interfaces/web/web_player.py` | 创建 FastAPI 应用、登录校验、播放器接口、`/api/stream` 实时推送和静态文件挂载 |
| `src/interfaces/web/web_player_admin.py` | 后台路由的兼容入口，对外导出 `admin_router` |
| `src/interfaces/web/admin/` | 后台各功能接口：`pages` / `auth` / `config` / `music` / `plugins` / `members` / `articles` / `shared` |
| `src/interfaces/web/web_player_config.py` | 配置校验、`config/settings.yaml` 原子写回和热更新 |
| `ui/src/admin/` | 管理后台 React 19 + TypeScript 源码（含插件市场与动态插件 UI 宿主 `pluginHost.tsx`） |
| `ui/src/player/` | Web 播放器 React 19 + TypeScript 源码（带 SSE 实时同步） |
| `ui/public/` | 前端入口 HTML 和编译输出目录（`bundle/` 编译产物已忽略，不提交 Git） |

本地开发或直接源码运行时，在 `ui/` 目录打包管理后台和 Web 播放器：

```bash
cd ui
npm ci
npm run typecheck
npm run build
```

也可以按需单独打包：`npm run build:admin` 或 `npm run build:player`。带后台页面或独立网页的插件前端已在云端插件仓库发版时预编译打入 zip 包，部署和运行 Bot 均无需为插件安装 Node.js。

## 相关文档

- [系统架构](architecture.md) — 播放器实时推送、播放控制和 Redis 键约定
- [配置说明](configuration.md) — `web_player` 等配置项
