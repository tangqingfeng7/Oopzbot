# 系统架构

## 架构图

```
                    Oopz 平台
                       │
                  WebSocket 连接
                       │
                       ▼
              ┌──────────────────┐
              │  oopz_sdk (依赖)  │  心跳保活 · 自动重连 · 凭据续期 · 事件解析
              └────────┬─────────┘
                       │
                       ▼
              ┌──────────────────┐
              │   oopz_session   │  应用会话：启动停止 · 凭据更新 · 事件回调
              └────────┬─────────┘
                        │
                        ▼
               ┌──────────────────┐
               │message_dispatcher│  有界分片 · 同频道保序 · 背压
               └────────┬─────────┘
                        ▼
                ┌───────────────┐
                │command_handler│  组装服务/插件 · 安全检查 · 分发命令
                └───────┬───────┘
                        │
              ┌─────────┴──────────┐
              ▼                    ▼
         ┌─────────┐          ┌────────────┐
         │  music  │          │  plugins   │
         │ 搜索/队列│          │  扩展命令   │
         │ 播放/缓存│          └────────────┘
         └────┬────┘
        ┌─────┴─────┐
        ▼           ▼
PlatformRegistry  MusicQueue / Redis
 (网易云/QQ/B站)  (连不上时退回内存队列)
  │
  ▼
NeteaseCloud API (:3000)

         ┌─────────────────────────────────┐
         │      SenderGateway              │
         │  消息规则 / 图片上传 / 域操作    │
         │  底层由 oopz_sdk 完成 RSA 签名   │
         └──────────────┬──────────────────┘
                        │
                   ┌────┴────┐
                   ▼         ▼
              Oopz API   Oopz CDN
                             │
                storage (aiosqlite 持久连接 + 版本化建表升级)

  ┌──────────────────────────┐  进程内直接调用 ┌──────────────────────┐
  │ interfaces/web           │◄──────────────►│ infrastructure/music │
  │  ├ runtime.py (共享对象) │ 控制播放 /      │  ├ handler.py        │
  │  ├ web_player.py         │ 推送播放状态    │  └ playback_engine.py│
  │  └ admin/ (后台接口)     │ 共用音乐平台缓存 │                      │
  │    (FastAPI :8080)       │                │  voice_browser.py    │
  └──────────┬───────────────┘                └──────────┬───────────┘
             │                                           │
   ┌─────────┴──────────┐                        Agora RTC (语音频道)
   │  Nginx / OpenResty │                                │
   │  :80 → 301 HTTPS   │           项目 agora_player.html
   │  :443 (HTTPS+SSL)  │           Playwright/Selenium（崩了自动重启重进）
   │  /api/stream (SSE) │           音频推流/暂停/跳转/音量
   └─────────┬──────────┘
             │
        浏览器 (Web UI)
             │
        ui/ (管理后台 · Web 播放器)
        plugins/screen_share/ (屏幕共享插件自带前端)
```

## 技术栈

主程序跑在**单个 asyncio 事件循环**里：平台通信、数据库、Redis、HTTP 和 Web 服务都是异步的，不再自己开一堆工作线程。

只有少数必须阻塞的操作会放到线程里跑（比如下载文件、处理图片走 `asyncio.to_thread`）；语音推流用的浏览器（Playwright / Selenium）由 SDK 在单独线程里驱动，浏览器一旦意外崩溃或断开，`ProjectBrowserVoiceTransport` 会自动重启并重新进频道。

| 类别 | 技术 |
|------|------|
| 运行时 | Python 3.10+（CI 跑 3.10 / 3.11，Docker 镜像用 3.11） |
| 平台通信 | `oopz_sdk`（aiohttp WebSocket + HTTP） |
| Web 服务 | FastAPI + Uvicorn（:8080）+ Nginx / OpenResty（:80/:443） |
| 前端 UI | React 19 + TypeScript + Framer Motion + Vite（源码都在 `ui/src/`，打包产物不进 Git，由 Docker 或 `deploy.py` 编出来） |
| 队列与会话 | `redis.asyncio`（播放队列、播放状态、屏幕共享和后台会话），Redis 挂了会临时切到内存，恢复后再切回来 |
| 数据库 | `aiosqlite` 持久连接（WAL 模式 + `user_version` 版本升级），核心和插件各自管自己的表 |
| HTTP 客户端 | aiohttp（`infrastructure/http/client.py` 统一管连接池、代理和超时） |
| 加密签名 | cryptography（RSA PKCS1v15 + SHA256），由 SDK 完成 |
| 音乐 API | NeteaseCloudMusicApi（Node.js） |
| 语音推流 | Agora Web SDK（优先 Playwright，不行再退回 Selenium） |

## 项目结构

```
├── main.py                              # 入口：初始化配置、数据库、启动 Bot
├── deploy.py                            # 一键部署脚本
├── Dockerfile                           # 两阶段镜像构建
├── requirements.txt                     # Python 依赖
├── config/                              # 运行配置目录
│   ├── settings.example.yaml            # 配置模板
│   ├── settings.yaml                    # 实际配置
│   ├── private_key.pem                  # RSA 私钥
│   └── plugins/<插件名>/                 # 插件配置
│
├── src/                                 # 核心代码，按职责分四个目录
│   ├── domain/                          # 纯业务规则、数据结构和插件接口定义
│   │   ├── community/                   # 社区和域相关模型
│   │   ├── playback/                    # 播放命令和规则
│   │   ├── plugins/                     # 插件基类和配置规范
│   │   └── routing/                     # 命令匹配和帮助分组
│   ├── application/                     # 启动组装和主要业务流程
│   │   ├── bootstrap.py                 # 启动时把各模块串起来
│   │   ├── runtime.py                   # 主程序启停流程
│   │   ├── lifecycle/                   # 后台任务、Oopz 会话、配置热更新、优雅退出
│   │   └── services/                    # 路由、社区管理、播放控制、安全撤回等具体功能
│   ├── infrastructure/                  # 对接外部服务和底层工具
│   │   ├── config/                      # settings.yaml / private_key.pem 读写、域配置、路径、日志
│   │   ├── storage/                     # SQLite 持久连接、表升级、OneBot 迁移
│   │   ├── redis/                       # Redis 客户端、内存兜底、音乐队列和键名
│   │   ├── http/                        # 共享 aiohttp 连接池、代理规则和远端抓取安全检查
│   │   ├── runtime/                     # 运行状态、缓存、分片消息分发和插件加载管理
│   │   ├── oopz/                        # Oopz 连接、发消息、凭据保存、名称缓存、在玩状态、voice_browser.py
│   │   └── music/                       # handler.py、playback_engine.py、audio_playback.py、多平台音乐实现
│   └── interfaces/                      # 对外入口
│       ├── bot/                         # 接频道消息和命令
│       └── web/                         # FastAPI 路由和页面
│           ├── runtime.py               # 集中放 Web 用到的共享对象
│           ├── web_player.py            # 创建 FastAPI 应用、登录校验、播放器接口和 /api/stream 推送
│           ├── web_player_admin.py      # 后台路由的兼容入口
│           ├── web_player_config.py     # Web 和后台配置热更新、写回磁盘
│           ├── web_link_token.py        # 播放器访问链接令牌
│           ├── plugin_routes.py         # 动态挂载插件页面和后台导航
│           └── admin/                   # 后台各模块接口（登录/配置/音乐/成员/帖子/插件）
│
├── ui/                                  # 主程序前端
│   ├── package.json                     # 打包脚本
│   ├── vite.admin.config.ts             # 管理后台打包配置 → ui/public/admin/bundle/
│   ├── vite.player.config.ts            # Web 播放器打包配置 → ui/public/player/bundle/
│   ├── src/
│   │   ├── admin/                       # 管理后台源码
│   │   └── player/                      # Web 播放器源码
│   └── public/                          # HTML 入口页和静态图
│
├── plugins/                             # 目录化插件（和核心代码解耦）
│   ├── delta_force/                     # 三角洲行动查询与推送（自己管表和状态）
│   ├── lol_ban/                         # LOL 封号查询
│   ├── lol_fa8/                         # LOL 战绩查询
│   ├── apex/                            # Apex Legends 战绩查询
│   ├── arc_raiders/                     # ARC Raiders 物品与掉率查询
│   ├── steam_price/                     # Steam 查价与降价提醒
│   ├── daily_speech/                    # 每日一句
│   ├── stats/                           # 活跃排行、频道统计、点歌统计
│   ├── scheduler/                       # 定时消息与提醒
│   ├── keyword_reply/                   # 普通聊天关键词自动回复
│   ├── screen_share/                    # 网页屏幕共享
│   ├── _shared/                         # 插件公用基类
│   └── README.md
│
├── tools/                               # 独立工具
├── nginx/                               # 裸机
├── data/                                # 运行时数据
├── docs/                                # 项目文档
└── logs/                                # 日志文件
```

## 模块分工

### Oopz 通信层

平台协议（签名、WebSocket、事件模型、OneBot 适配器）由安装的 `oopz-sdk` 提供，语音推流页面放在 `src/infrastructure/oopz/assets/voice/agora_player.html`。

项目自己维护的适配层：

| 模块 | 做什么 |
|------|------|
| `infrastructure/oopz/sender_gateway.py` | 封装发消息、默认频道、按域公告样式、上传图片、自动撤回和域管理操作 |
| `application/lifecycle/oopz_session.py` | 组装 `OopzConfig`，管 SDK 启停和事件回调；凭据缺失或快过期时自动重登 |
| `infrastructure/oopz/connection.py` | 管 HTTP/WebSocket 代理、超时、断线探活和频道变更后的缓存清理 |
| `infrastructure/oopz/voice_browser.py` | 语音推流浏览器管理（Playwright 优先，Selenium 兜底），浏览器挂了自动拉起并重新进频道 |
| `infrastructure/oopz/credentials.py` | 把凭据原子写进 `config/settings.yaml` 和 `config/private_key.pem`，写一半失败会回滚 |

SDK 遇到非 200、空返回或业务失败时直接抛 `OopzApiError`，限流抛 `OopzRateLimitError`。

### 异步代码的设计原则

1. **同步地方只读缓存，不做网络/数据库请求**。属性之类不能 `await` 的地方，拆成同步版（读缓存）和异步版（发请求并回写缓存）。
2. **外部请求都要带超时**。超时配在 `ClientSession` 或单次请求上，`tests/test_oopz_sender_timeout.py` 会自动检查有没有漏配。

### Music 模块（组合替代继承）

| 模块 | 做什么 |
|------|------|
| `infrastructure/music/handler.py` | `MusicHandler`：搜歌、多域队列、喜欢列表缓存、直接响应网页控制指令、通知播放状态变化 |
| `infrastructure/music/playback_engine.py` | `PlaybackEngine`：不再用 Mixin 继承，直接组合进 `MusicHandler`，负责下载预加载、推流、自动切歌和生成播放器链接 |
| `infrastructure/music/audio_playback.py` | 控制语音播放器的播放、暂停、跳转和音量 |
| `infrastructure/music/platform.py` | `PlatformRegistry`：统一管理网易云、QQ、B站平台，Bot 和 Web 共用同一份实例和缓存 |

### Web 与管理后台模块

| 模块 | 做什么 |
|------|------|
| `interfaces/web/runtime.py` | `WebRuntimeState`：把 Web 要用到的发送器、音乐模块、插件、Redis 和播放器状态推送集中放一起，不靠模块全局变量 |
| `interfaces/web/web_player.py` | `create_web_app()` 工厂函数、权限拦截中间件、播放器 `/api/*` 和 `/api/stream` 实时推送 |
| `interfaces/web/web_player_admin.py` | 后台路由的兼容入口，对外导出 `admin_router` |
| `interfaces/web/admin/` | 后台各个功能路由（登录和导航 `/admin/api/nav`、配置、音乐、成员、帖子、插件） |
| `interfaces/web/web_player_config.py` | 配置校验、`config/settings.yaml` 原子保存和热更新 |
| `plugins/screen_share/` | 屏幕共享插件，动态挂页面和后台接口，用 Redis 管会话、签发声网 Token |

## 数据库表结构

`src/infrastructure/storage/database.py` 复用持久的 `aiosqlite` 连接，并用 `PRAGMA user_version` 管理表结构升级。核心只建下面前 5 张表，插件各自的表在插件加载时自己建：

| 表名 | 归属 | 用途 | 关键字段 |
|------|------|------|----------|
| `image_cache` | 核心 | 封面图片缓存 | source_id, oopz_url, use_count |
| `song_cache` | 核心 | 跨平台歌曲信息与播放次数缓存 | song_id, platform, song_name, play_count |
| `play_history` | 核心 | 逐次播放历史 | song_cache_id, platform, channel_id, user_id, played_at |
| `statistics` | 核心 | 每日播放、缓存命中与平台分布汇总 | date, total_plays, cache_hits, cache_misses, platform_breakdown |
| `area_invite_requests` | 核心 | Bot 私信收到的待审批域邀请 | code, sender_id, area_id, state, received_at, processed_at |
| `scheduled_messages` / `reminders` | `scheduler` 插件 | 定时频道消息与用户提醒 | name, cron_hour, cron_minute, fire_at, fired |
| `message_stats` | `stats` 插件 | 按日期、频道、域和用户统计的消息数 | date, channel_id, area_id, user_id, message_count |
| `delta_force_*` | `delta_force` 插件 | 三角洲活跃账号、特勤处与每日密码推送订阅 | user_id, channel_id, area_id, updated_at |
| `steam_*` | `steam_price` 插件 | Steam 降价监控订阅 | app_id, channel_id, target_price |

OneBot v11 的数字 ID 与消息映射由 `oopz_sdk` 单独存在 `data/onebot_v11.sqlite3`。

## Web 播放器与实时同步

### 工作方式

Web 播放器和管理后台的前端源码都在 `ui/src/`，用 Vite 分别打包到 `ui/public/admin/bundle/` 和 `ui/public/player/bundle/`；屏幕共享插件自己的前端源码放在 `plugins/screen_share/client/`，单独编译到插件自己的 `assets/app.js`。

- **实时推送**：播放器连上 `GET /api/stream`（SSE）后，只要切歌、入队、改播放模式或调音量，后端会立刻把最新状态推给浏览器；断线时前端会自动重连，断开期间临时退回每 3 秒轮询一次。
- **直接控制**：点歌、暂停、切歌、调音量这些操作不再塞进 Redis 等轮询，而是进程内直接调 `MusicHandler.dispatch_web_command()` 执行。
- **共用平台缓存**：Bot 和 Web 共用同一个音乐平台注册表和“我喜欢的音乐”缓存，不会各拉各的。

```
浏览器 (ui/public/player.html · ui/public/admin/)
  │
  ▼
Nginx / OpenResty (:80 HTTP, :443 HTTPS)
  │  / → bot:8080
  │  = /api/stream → bot:8080 (SSE，关闭代理缓冲)
  │  /admin/api/overview/stream → bot:8080 (SSE，关闭代理缓冲)
  ▼
interfaces/web/web_player.py (create_web_app + WebRuntimeState)
  │  ├── 读写 Redis：music:<area>:current / queue / play_state / play_mode, music:volume
  │  └── 进程内直接调 MusicHandler.dispatch_web_command → PlaybackEngine
  ▼
SDK Voice → infrastructure/oopz/voice_browser.py → agora_player.html（崩了自动恢复）
  │  Agora Web SDK：推流/暂停/跳转/音量
  ▼
Agora RTC (语音频道)
```

屏幕共享共用同一套 FastAPI 和 Redis，但不碰音乐队列，Bot 也不会进语音频道：

```text
Oopz 文字频道命令
  │  Bot 私信单次发起链接
  ▼
plugins/screen_share/web.py ──► plugins/screen_share/service.py ──► Redis 会话/令牌哈希
  │                                  │
  │ 发起端 host / 观看端 audience       └── AccessToken2（服务端签发）
  ▼
Agora RTC 独立屏幕共享频道
  │
  └── plugins/screen_share/admin.py 列出或结束指定会话
```

### Redis 键约定

`MusicQueue(area)` 把每个域的播放状态写在 `music:<area>:<suffix>` 下面，不同域的队列、当前歌曲、默认频道、进度和播放模式互不干扰。音量和 Web/Admin 会话是全局键。

| 键或键族 | 类型 | 作用域 | 说明 |
|------------|------|--------|------|
| `music:<area>:queue` | List (JSON[]) | 域隔离 | 指定域的播放队列 |
| `music:<area>:current` | String (JSON) | 域隔离 | 指定域当前播放歌曲 |
| `music:<area>:default_channel` | String | 域隔离 | 指定域的默认播放频道 |
| `music:<area>:play_state` | String (JSON) | 域隔离 | 指定域的进度、时长与暂停状态 |
| `music:<area>:play_mode` | String | 域隔离 | 指定域的 `list` / `single` / `shuffle` / `stop` 播放模式；`stop` 表示当前歌曲自然播完后停止并清空待播队列 |
| `music:volume` | String | 全局 | 当前音量（0–100） |
| `music:web_access_token` | String | 全局 | `/w/{token}` 播放器访问令牌，可配置有效期 |
| `music:web_active_area` | String | 全局 | 当前 Web 播放器关联的活跃域 |
| `music:web_last_access` | String (timestamp) | 全局 | 播放器最近访问时间，用于空闲释放 |
| `music:admin_session:<token>` | String | 全局键族 | Admin 登录会话存活标记，可配置有效期 |
| `screen_share:session:<id>` | String (JSON) | 共享会话 | 会话状态、域/频道、发起者、心跳与过期时间 |
| `screen_share:{presenter,auth,viewer}:<hash>` | String | 令牌映射 | 只保存链接或授权令牌的 SHA-256 哈希 |
| `screen_share:user:<user_hash>` | String | 用户索引 | 保证每个用户同时最多一个会话 |
| `screen_share:channel:<scope>:<session_id>` | String | 频道索引 | 同一文字频道的多会话索引 |

### Web API 端点

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/stream` | SSE 实时状态流（推送 `event: state`、`event: unauthorized` 和心跳） |
| GET | `/api/status` | 当前播放状态（歌曲信息、进度、暂停、音量） |
| GET | `/api/queue` | 播放队列 |
| GET | `/api/lyric?id=<song_id>&platform=<platform>` | 歌词 + 翻译歌词（支持多平台） |
| GET | `/api/search?keyword=<kw>&limit=<n>` | 搜索歌曲 |
| GET | `/api/liked?page=<n>&limit=<n>[&keyword=<kw>]` | 喜欢的音乐（分页）；带 `keyword` 时在全部喜欢里搜索后分页 |
| POST | `/api/add` | 加歌到队列（同时发频道通知并刷新前端状态） |
| POST | `/api/control` | 播放控制（action: next/clear/stop/pause/resume/seek/volume/mode） |
| POST | `/api/queue/action` | 队列操作（action: remove/top, index） |
| POST | `/api/liked/refresh` | 刷新喜欢列表缓存 |
