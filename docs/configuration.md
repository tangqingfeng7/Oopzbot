# 配置说明

## 创建配置文件

Linux / macOS：

```shell
cp config/settings.example.yaml config/settings.yaml
```

Windows PowerShell：

```powershell
Copy-Item config/settings.example.yaml config/settings.yaml
```

用一键部署脚本（`./deploy.sh` 或 `deploy.bat`）的话这一步会自动完成。若从旧版本升级且目录中存在历史 `config.py` / `private_key.py`（或 Docker 旧版 `config/runtime.py` / `config/private_key.py`），首次启动会自动无损迁移为 `config/settings.yaml` 与 `config/private_key.pem`。

> 主要登录方式是管理后台账号密码登录；命令行 [凭据获取工具](credential-tool.md) 只作为后台登录不可用时的备用方案。

## config/settings.yaml 配置项

### Oopz 平台配置 (`oopz`)

| 配置项 | 说明 |
|--------|------|
| `login_phone` | Oopz 登录手机号 / 账号。填了以后，启动时会用账号密码刷新凭据 |
| `login_password` | Oopz 登录密码。留空时仍可在管理后台临时输入 |
| `person_uid` | Oopz 用户 UID |
| `device_id` | 设备 ID |
| `jwt_token` | JWT Token |
| `default_area` | 默认区域 ID |
| `default_channel` | 默认频道 ID |
| `voice_chat` | 是否接收所有已加入域的语音频道文字消息并响应命令，默认 `true`；服务端不推送语音频道消息，因此每 3 秒拉取有人在的语音频道，有人在的频道由进出频道事件维护；运行中新加入的域需重启后生效 |
| `base_url` | 网关 API 地址（默认 `https://gateway.oopz.cn`） |
| `ws_url` | 留空时按 `base_url` 配对官方 WebSocket 线路；显式地址优先 |
| `use_announcement_style` | Bot 发送消息默认是否使用公告样式（`styleTags: ["IMPORTANT"]`）。可在 admin 后台 → 域配置 → 公告样式 给单个域覆盖 |
| `proxy` | 代理配置：留空走系统代理；`false` / `"direct"` 表示直连 |
| `agora_app_id` | Oopz 语音频道使用的 Agora App ID |
| `agora_init_timeout` | 语音浏览器初始化等待秒数 |

首次进入语音频道时才启动语音浏览器。退房后保留约 5 分钟，期间再次进频道可直接复用。空闲释放后，下次进频道需要重新加载语音 SDK。

`login_phone`、`login_password` 是主要登录配置。程序启动时如果这两项有值，会先用账号密码直接登录并刷新 `person_uid`、`device_id`、`jwt_token` 和 `config/private_key.pem`。

管理后台的“OOPZ 账号密码登录”使用同一套入口：页面里填了账号密码就用页面输入；页面留空时会改用 `config/settings.yaml` 里的账号密码。后台通过 SDK 调用 Oopz 登录接口，失败时显示实际原因。需要人工完成网页验证时，运行 `tools/credential_tool.py` 获取并保存凭据；工具使用 SDK 判断 JWT 是否过期。

凭据工具与应用共用保存逻辑。只捕获到部分字段时，未取得的字段和私钥保持原值；同时取得配置凭据和私钥时成对原子写入，失败整体回滚。工具仍会保存 `data/credentials.txt`，便于人工查看捕获结果。

### 官方备用线路

主网关返回 HTTP 567 时，可以选择官方备用线路，避免 HTTP 已切换而事件连接仍使用主线路。
在 `config/settings.yaml` 中设置：

```yaml
oopz:
  base_url: "https://gateway1.oopz.cn"
  ws_url: ""
```

使用 Docker Compose 时，可在项目根目录的 `.env` 中配置两项并重建容器：

```dotenv
BOT_OOPZ_BASE_URL=https://gateway1.oopz.cn
BOT_OOPZ_WS_URL=wss://ws1.oopz.cn
```

修改后执行 `docker compose up -d --force-recreate bot`。
若使用单独的 `docker.env` 文件，则执行
`docker compose --env-file docker.env up -d --force-recreate bot`。
未设置的线路变量不会传入容器，继续使用 `config/settings.yaml` 中的配置。

环境变量优先于 `config/settings.yaml`；`BOT_OOPZ_WS_URL=` 空值可清除旧配置中的固定地址，恢复自动配对。
配对仅在启动时创建 SDK 配置时执行。已知配对为 `gateway/ws`、`gateway1/ws1`、
`gateway2/ws2`、`gateway-web1/ws-web1`，均使用 `.oopz.cn` 官方域名与 HTTPS/WSS。
未知 HTTP 网关不会被猜测成新的 WebSocket 域名，未指定事件地址时仍使用主线路。

这些设置只选择 API 与事件线路，不会改写账号密码登录接口。
备用线路不保证在所有网络下可用；WebSocket 认证成功也不代表 HTTP 凭据有效，
HTTP 返回 401/428 时仍应检查凭据或在后台重新登录。

### 本地代理别名端口 (`proxy_alias`)

`oopz.proxy` 填 `"clash"` / `"mihomo"` 等别名时，使用此处的本机端口；改了 Clash/mihomo 监听端口只需在这里调整。

| 配置项 | 说明 |
|--------|------|
| `host` | 本地代理监听地址（默认 `127.0.0.1`） |
| `http_port` | HTTP 代理端口（clash/mihomo，默认 `7890`） |
| `socks_port` | SOCKS 代理端口（默认 `7891`） |

### Redis 配置 (`redis`)

| 配置项 | 说明 |
|--------|------|
| `host` | Redis 地址（默认 `127.0.0.1`） |
| `port` | Redis 端口（默认 `6379`） |
| `password` | Redis 密码（默认为空） |
| `db` | 数据库编号（默认 `0`） |
| `socket_connect_timeout` | 建连超时秒数（默认 `3.0`） |
| `socket_timeout` | 网络读写超时秒数（默认 `5.0`） |
| `health_check_interval` | 连接健康检查间隔秒数（默认 `30`） |

### 网易云音乐 (`netease`)

| 配置项 | 说明 |
|--------|------|
| `base_url` | 网易云 API 服务地址（默认 `http://localhost:3000`） |
| `cookie` | 登录后的 MUSIC_U Cookie（可选） |
| `auto_start_path` | 相对于项目根目录的 API 目录名（如 `"NeteaseCloudMusicApi"`），留空则不自动启动 |
| `audio_download_timeout` | 音频下载读超时（秒），弱网可调大（默认 `120`） |
| `audio_download_retries` | 下载失败后重试次数（默认 `2`） |
| `audio_quality` | 音质档位：`"standard"`（体积小/弱网友好）或 `"exhigh"`（音质更好） |

推流播放时会自动预加载队首下一首，减少切歌间隙与卡顿；弱网下可适当调大 `audio_download_timeout`、`audio_download_retries`，或使用 `audio_quality: "standard"`。

### QQ 音乐 (`qq_music`)

需自行部署 QQMusicApi 服务。

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（默认 `false`） |
| `base_url` | QQ 音乐 API 服务地址（默认 `http://localhost:3300`） |
| `cookie` | 登录后的 Cookie（可选） |

### B 站音乐 (`bilibili_music`)

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（默认 `false`） |
| `cookie` | B 站 Cookie（可选，获取更高音质需要） |

### 音乐播放 (`music`)

| 配置项 | 说明 |
|--------|------|
| `auto_play_enabled` | 队列播完后是否自动随机播放喜欢列表（默认 `true`） |
| `default_volume` | 默认音量 0-100（默认 `50`） |

### LOL 封号查询插件 (`config/plugins/lol_ban/config.json`)

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（默认 `false`） |
| `api_url` | 查询 API 地址 |
| `token` | API 认证令牌 |
| `proxy` | 代理地址，留空走系统代理 |

### FA8 战绩查询插件 (`config/plugins/lol_fa8/config.json`)

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（默认 `false`） |
| `username` | FA8 登录账号 |
| `password` | FA8 登录密码 |
| `session_cookie` | 在 `https://fa.3ui.cc` 完成登录验证后取得的 Cookie，例如 `sign=...` |

新版登录需要极验验证，使用浏览器登录后的 `session_cookie` 复用会话。打开浏览器开发者工具的 Network（网络），在该站点请求的请求标头中复制 Cookie 值，写入本地 `config.json` 后重新加载插件。会话失效时重新登录并更新此字段。

战绩查询按“召唤师名#数字编号”自动识别所属大区。命令中的大区名或 `1`～`5` 用于核对结果，原服务器名按所属的联盟大区匹配；`default_area` 不再生效。

命令示例见 [机器人命令](commands.md)。

### 三角洲插件 (`config/plugins/delta_force/config.json`)

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（配置规范默认 `false`，`example.json` 默认 `true`；设为 `false` 时不启动推送并拒绝执行命令） |
| `api_key` | 三角洲后端 API Key（必填） |
| `client_id` | 三角洲后端 client ID（必填） |
| `api_mode` | API 地址选择模式，默认 `auto` |
| `base_urls` | 后端地址列表，`auto` 模式下按顺序故障切换 |
| `login_timeout_sec` | 二维码登录总超时（秒） |
| `login_poll_interval_sec` | 二维码状态轮询间隔（秒） |
| `login_delivery_mode` | 二维码投递方式：`private_message`（私信）或 `temp_channel`（临时频道） |
| `login_success_notice_delay_sec` | 临时频道模式下，登录结束提示保留多久后自动删频道（秒，默认 `10`） |
| `request_timeout_sec` | 单次 HTTP 请求超时（秒） |
| `request_retries` | 单个后端地址最大重试次数 |
| `daily_keyword_push_check_interval_sec` | 每日密码定时推送检查间隔（秒，默认 `60`，最小 `30`） |
| `daily_keyword_push_time` | 每日密码定时推送时间（`HH:MM`，默认 `08:00`） |
| `place_push_interval_sec` | 特勤处制造完成推送轮询间隔（秒，默认 `60`，最小 `15`） |
| `render_timeout_sec` | 海报渲染超时（秒） |
| `render_width` | 海报截图宽度 |
| `render_scale` | 预留渲染缩放参数 |
| `temp_dir` | 三角洲插件运行时目录（用于二维码和临时渲染文件） |

说明：

- `login_delivery_mode` 默认为 `private_message`。
- 设为 `temp_channel` 时，插件会创建仅登录用户可见的临时文字频道发送二维码；登录成功、超时、过期或其他终止场景提示后会自动删频道。
- 若所选私密投递方式（私信或受限临时频道）失败，插件会中止本次登录并清理二维码与临时频道，不会回退到公屏发送二维码。
- `temp_dir/qrs` 会在插件加载时自动清理过期二维码文件。
- 每日密码定时推送会按 `daily_keyword_push_time` 在所有已订阅频道每日推送一次。
- 特勤处制造完成推送会按 `place_push_interval_sec` 周期轮询当前已订阅频道，并在检测到生产任务完成时推送到原频道。

### 关键词自动回复插件 (`config/plugins/keyword_reply/config.json`)

| 配置项 | 说明 |
|--------|------|
| `keyword_replies` | 关键词 → 回复内容的映射；普通聊天消息（不是 @bot 也不是 / 命令）先整句匹配，再按包含匹配，不区分大小写 |

后台“关键词”页面可直接编辑，保存后立即生效。卸载 `keyword_reply` 插件即关闭自动回复。

### 定时任务插件 (`config/plugins/scheduler/config.json`)

管理员定时消息与用户提醒，后台“定时”页面管理定时消息和查看待执行提醒。卸载 `scheduler` 插件即同时关闭两者。

| 配置项 | 说明 |
|--------|------|
| `scheduled_check_interval_seconds` | 定时消息检查间隔（秒，`10`～`3600`，默认 `30`） |
| `reminder_check_interval_seconds` | 提醒检查间隔（秒，`5`～`3600`，默认 `15`） |
| `reminder_max_per_user` | 每用户最多的待执行提醒数（默认 `5`） |
| `reminder_max_delay_hours` | 提醒最远可设置到多少小时后（默认 `72`） |

### 统计与每日一句插件

`stats` 插件提供活跃排行、频道统计、点歌排行、最近播放和后台“活跃”页面，消息记录开关由插件自身配置 `config/plugins/stats/config.json` 管理；`daily_speech` 插件提供每日一句，无配置项。

升级后首次发现的插件会默认加载；手动卸载过的插件会保持卸载，记录在 `data/plugin_runtime_state.json` 的 `known_plugins` 中。

### Web 播放器 (`web_player`)

| 配置项 | 说明 |
|--------|------|
| `host` | 监听地址（默认 `0.0.0.0`） |
| `port` | 监听端口（默认 `8080`）；使用 Nginx 反代时此端口仅内部访问 |
| `url` | 对外访问地址，留空则自动检测公网 IP；使用 Nginx 反代时填写 `https://你的域名` |
| `token_ttl_seconds` | Web 随机访问令牌有效期（秒），`0` 表示不过期（不建议） |
| `cookie_max_age_seconds` | 浏览器 cookie 有效期（秒）；留空时默认跟 `token_ttl_seconds` 一致 |
| `cookie_secure` | 是否仅在 HTTPS 下发送 cookie（使用 Nginx + SSL 时设为 `true`） |
| `send_link_enabled` | 是否在点歌通知中发送 Web 播放器链接（默认 `true`） |
| `link_idle_release_seconds` | 播放列表空闲超时后释放随机链接（秒，`0` 表示不释放） |
| `admin_path` | 管理后台访问路径前缀（默认 `/admin`）；改为随机路径（如 `/ops-9f3k2m`）后，原 `/admin` 与后台前端产物均返回 `404`，不依赖 Nginx 即可隐藏后台入口 |
| `trusted_proxy_cidrs` | 允许提供 `X-Forwarded-For` / `X-Real-IP` 的 TCP 对端网段；默认仅回环 |

> **注意**：长期配置只认 `config/settings.yaml`。管理后台 `/admin` -> 配置页面保存时会原子写回 `config/settings.yaml`，并同步更新当前进程；其中 `web_player.host`、`web_player.port` 与插件根目录修改会在重启服务后生效，页面会区分显示当前生效值与已保存值。
> `trust_proxy_header` 不再兼容；检测到该旧项时启动会失败，并提示迁移到 `trusted_proxy_cidrs`。

### 网页屏幕共享插件 (`config/plugins/screen_share/config.json`)

在插件管理中配置并加载 `screen_share`，或执行 `/loadplugin screen_share`。

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用网页屏幕共享（默认 `false`） |
| `agora_app_id` | 自有声网项目的 32 位 App ID，不复用 Oopz 语音配置 |
| `agora_app_certificate` | 声网 App Certificate；后台按敏感字段处理 |
| `presenter_link_ttl_seconds` | 私信发起链接的有效期（默认 `600` 秒） |
| `session_max_seconds` | 单次共享最长时长（默认 `14400` 秒） |
| `rtc_token_ttl_seconds` | RTC Token 有效期；网页会在过期前自动续期 |
| `default_quality` | `2k` 最高画质、`1080p` 清晰优先或 `720p` 流畅优先 |

此功能由 `screen_share` 插件提供，必须使用真实 Redis；Redis 降级为内存队列时会拒绝创建共享。对外 `web_player.url` 必须是 HTTPS 地址（本机开发可用 localhost）。声网控制台还必须开启“连麦鉴权”，才能在服务端强制观看者只读。运行参数位于「插件 → screen_share → 配置」，域级角色权限位于「域管理 → 域配置」（存储在 `area_configs.<area_id>.plugin_settings.screen_share.role_ids`）。同一文字频道支持多人同时共享，每个用户同时最多一个会话；独立的“屏幕共享”后台页可观看、复制链接或结束指定会话。

### SDK 内置 OneBot v11 服务 (`onebot_v11`)

SDK 内置 OneBot v11 服务默认关闭。启用后，当前 Oopz Bot 会继续照常运行，同时额外提供 OneBot v11 HTTP / WebSocket 接口，适合接 NoneBot、AstrBot、Hoshino 等外部程序。

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（默认 `false`） |
| `host` | 监听地址（默认 `127.0.0.1`） |
| `port` | 监听端口（默认 `6700`） |
| `access_token` | OneBot 鉴权 token，留空则不鉴权 |
| `secret` | HTTP POST 上报签名密钥 |
| `db_path` | OneBot 数字 ID 与消息映射库，默认 `data/onebot_v11.sqlite3` |
| `enable_http` | 是否启用 HTTP action 接口 |
| `enable_ws` | 是否启用正向 WebSocket |
| `enable_http_post` | 是否启用 HTTP POST 事件上报 |
| `http_post_urls` | HTTP POST 上报地址列表 |
| `http_post_timeout` | HTTP POST 上报超时秒数，`0` 表示使用默认超时 |
| `enable_ws_reverse` | 是否启用反向 WebSocket |
| `ws_reverse_url` | 反向 WebSocket Universal 地址 |
| `ws_reverse_api_url` | 反向 WebSocket API 地址 |
| `ws_reverse_event_url` | 反向 WebSocket Event 地址 |
| `ws_reverse_reconnect_interval` | 反向 WebSocket 断线重连间隔秒数 |
| `send_connect_event` | WebSocket 连接建立后是否发送生命周期事件 |
| `enable_area_scoped_group_ban` | 是否启用 `set_group_ban`，会映射为 Oopz 域成员禁言 |
| `enable_set_group_kick_as_area_kick` | 是否启用 `set_group_kick`，会映射为移出域或封禁 |
| `enable_set_group_leave_as_area_leave` | 是否启用 `set_group_leave`，会映射为离开对应 Oopz 域 |

详细使用方式见 [SDK 内置 OneBot v11 适配](onebot-v11.md)。

### 自动撤回 (`auto_recall`)

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用自动撤回（默认 `false`） |
| `delay` | 自动撤回延迟秒数（默认 `30`） |
| `max_pending` | 最多等待撤回的消息数，防止刷屏占用内存（默认 `1000`） |

### 域成员加入/退出通知 (`area_join_notify`)

用户加入或退出当前域时，Bot 在公屏发送欢迎/再见消息，并同步生成 OneBot v11 的群成员增减事件。默认通过域管理日志接口轮询加入/退出记录；管理日志无权限或连续鉴权失败时会自动改用成员列表快照对比，也可以显式配置为 `member_snapshot`。

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用（默认 `false`） |
| `event_source` | 成员事件来源，默认 `operate_logs`。可选：`operate_logs`=轮询域管理日志；`member_snapshot`=轮询成员列表并对比快照 |
| `message_template` | 加入时消息模板，占位符：`{name}`、`{uid}`（默认 `"欢迎 {name} 加入域～"`） |
| `message_template_leave` | 全局退出消息模板，支持 `{name}`、`{uid}` 或固定文本（默认 `"{name} 已退出域"`）；留空关闭继承此模板的域的退出提示，OneBot 成员事件仍推送 |
| `poll_interval_seconds` | 轮询等待间隔（秒），实际最小 5；一次完整检测还需加上接口请求耗时。遇到 429 会自动退避并临时放慢轮询 |
| `auto_assign_role_id` | 新人自动分配的身份组 ID，留空则不分配 |
| `auto_assign_role_name` | 或用身份组名称匹配（优先使用 `auto_assign_role_id`） |
| `member_fetch_max` | 单次成员快照翻页上限，包括管理日志不可用时的自动回退；超过该人数会跳过该域的快照对比并告警 |

域级 `leave_message` 非空时优先使用该域模板，留空则继承全局 `message_template_leave`。退域昵称优先使用已有名称缓存，缓存缺失时再查询用户资料。首次快照只建立当前成员基线，不补发启动前的退域通知；两次快照之间离开又重新加入也无法通过快照识别。

需配置 `default_area`、`default_channel`（或由 Bot 自动取第一个已加入域及第一个文字频道）。通知消息与 Bot 其他消息一致，默认是普通气泡；把 `use_announcement_style` 设为 `true`
才会用公告样式（Bot 不是高级管理员时服务端会拒绝发公告）。

### 消息统计 (`config/plugins/stats/config.json`)

消息记录与活跃排行已收敛到 `stats` 插件，可在插件配置中开关（默认启用）。

### Bot 当前动态 (`playing_state`)

管理员可在「配置 → 机器人 → 当前动态」设置，也可使用 [管理命令](commands.md#管理-1) 在线修改。

| 配置项 | 默认值 | 作用 |
|--------|--------|------|
| `enabled` | `true` | 动态总开关。关闭后向 Oopz 清空动态 |
| `sync_music` | `true` | 语音实际开始播放时显示当前歌曲，暂停或停播后恢复空闲默认动态 |
| `default_display` | `""` | 空闲动态类型。空串隐藏，`GAME` 显示「正在玩」，`MUSIC` 显示「正在听」 |
| `default_text` | `""` | 最长 64 字。GAME 使用自定义文案，留空时隐藏；MUSIC 使用歌名，留空时仅显示音乐软件 |
| `default_game_id` | `0` | GAME 图标编号，范围 0～999999。0 按文案匹配预设，其他编号可搭配自定义文案 |
| `default_music_app` | `"网易云音乐"` | 最长 32 字。用于默认 MUSIC 动态和无法识别来源的歌曲 |

播放中使用 `/status` 手动设置文案或清空动态，会覆盖当前歌曲的自动展示。暂停后恢复同一首歌仍保留手动设置；下一首实际开始播放时恢复联动。后台与命令回执会分别标明待同步的目标和 Oopz 最近确认的动态。清空请求失败时，连接恢复后会补发。

### 命令冷却 (`command_cooldown`)

| 配置项 | 说明 |
|--------|------|
| `enabled` | 是否启用命令冷却（默认 `false`） |
| `default_seconds` | 默认命令冷却时间（秒）（默认 `3`） |
| `exempt_admins` | 管理员是否免冷却（默认 `true`） |

### 多域配置 (`area_configs`)

为每个域配置独立参数，不配或留空则所有域共享全局配置。键为域 ID，值为该域的个性化配置：

| 配置项 | 说明 |
|--------|------|
| `name` | 域名称（仅供日志显示） |
| `default_channel` | 该域默认发送频道 ID |
| `welcome_message` / `leave_message` | 加入/退出消息模板，占位符 `{name}`、`{uid}` |
| `auto_assign_role_id` / `auto_assign_role_name` | 新人自动分配的身份组 ID / 名称 |
| `admin_uids` | 该域独立管理员，空则继承全局 `admin_uids` |
| `plugins_enabled` / `plugins_disabled` | 该域启用 / 禁用的插件名列表（`plugins_enabled` 为空=全部启用） |
| `plugin_settings` | 插件域级自定义配置字典（如 `plugin_settings.screen_share.role_ids`） |

### 云端插件市场 (`plugin_market`)

所有业务插件默认按需从云端仓库下载到 `data/plugins/`（不在源码目录中），通过管理后台「插件 → 插件市场」或频道命令 `/installplugin`、`/updateplugin`、`/removeplugin` 管理。

| 配置项 | 说明 |
|--------|------|
| `plugins_dir` | 插件安装目录，默认 `"data/plugins"`，支持相对路径或宿主机绝对路径 |
| `proxy` | 插件市场拉取索引与下载压缩包使用的代理；留空时自动继承 `oopz.proxy` |
| `github_mirror` | GitHub 镜像加速前缀（如 `https://gh-proxy.com`），仅对 GitHub 域名生效，留空直连 |
| `cache_ttl_seconds` | 仓库索引缓存秒数（`0`～`86400`，默认 `300`） |
| `sources` | 仓库源列表，每项包含 `id`、`name`、`url`、`enabled`；默认内置官方仓库源 `https://github.com/tangqingfeng7/Oopzbot-plugins/releases/latest/download/registry.json` |

### 权限控制 (`admin_uids`)

管理员 UID 列表。列表为空时默认安全关闭（fail-closed），所有管理命令不可用；在频道发送 `/setup` 可查看配置指引。

### 名称映射 (`name_map`)

手动配置 ID → 显示名称的映射，包含 `users`、`channels`、`areas` 三个子字典。Bot 运行时会自动发现新 ID 并记录到 `data/names.json`。

### Agora 语音频道 (`agora_app_id`)

`oopz.agora_app_id` 为 Oopz 平台使用的 Agora App ID，用于语音频道推流。通过无头浏览器运行 Agora Web SDK，内置崩溃检测与自动重进恢复。

#### 浏览器后端

| 后端 | 说明 |
|------|------|
| **Playwright**（优先） | 安装：`pip install playwright` 后执行 `playwright install chromium`。Linux/macOS 推荐。 |
| **Selenium**（回退） | 当 Playwright 不可用时自动启用（如 Windows 上 greenlet DLL 错误）。需已安装 `selenium`、`webdriver-manager`（见 `requirements.txt`），以及本机 **Chrome** 或 **Edge** 浏览器。 |

程序会依次尝试：Playwright → Selenium（Chrome，含 webdriver-manager / Selenium Manager）→ Selenium（Edge，仅 Windows）。启动成功时日志会显示 `后端=playwright` 或 `后端=selenium`。

#### 故障排除

- **“DLL load failed while importing _greenlet”**  
  Windows 上 Playwright 依赖的 greenlet 可能缺 VC++ 运行库。无需处理，程序会自动改用 Selenium；确保已安装 Chrome 或 Edge 并执行 `pip install -r requirements.txt`。

- **“Unable to obtain driver for chrome”**  
  Selenium 无法找到或下载 ChromeDriver。可尝试：  
  1. 确认本机已安装 [Chrome](https://www.google.com/chrome/) 或 Edge，并重新运行 `python main.py`（会尝试多种方式及 Edge）。  
  2. 手动下载与 Chrome 版本匹配的 [ChromeDriver](https://googlechromelabs.github.io/chrome-for-testing/)（如 chromedriver-win64.zip），解压后将 `chromedriver.exe` 所在目录加入系统 **PATH**。  
  3. Edge 驱动可从此处下载并加入 PATH：[Edge WebDriver](https://developer.microsoft.com/en-us/microsoft-edge/tools/webdriver/)。

- **不启用语音推流**  
  在 `oopz` 中不填 `agora_app_id`（或留空），则不会初始化浏览器，音乐点歌仍可用，仅无法在语音频道内播放。

## 环境变量覆盖

Docker 环境下可通过环境变量覆盖部分配置，无需修改 `config/settings.yaml`。
Compose 默认只把 `docker-compose.yml` 中明确声明的变量传给 Bot；下表标为
“否”的变量用于直接运行进程或自行启动容器，若需在现有 Compose 中使用，
还需将它显式加入 `services.bot.environment`。Compose 内部 Web 监听固定为
`0.0.0.0:8080`，以匹配健康检查与 Nginx 上游；直接运行时仍可使用
`BOT_WEB_HOST` / `BOT_WEB_PORT`。

Compose 直接将宿主机 `./config` 绑定挂载到容器内 `/app/config`，程序直接原子读写 `/app/config/settings.yaml` 与 `/app/config/private_key.pem`，也避免把敏感文件打进镜像。

| 环境变量 | 作用与优先级 | Compose 默认传入 |
|----------|----------|:----------------:|
| `BOT_REDIS_HOST` / `BOT_REDIS_PORT` / `BOT_REDIS_PASSWORD` / `BOT_REDIS_DB` | Redis 连接 | 是 |
| `BOT_REDIS_CONNECT_TIMEOUT` / `BOT_REDIS_SOCKET_TIMEOUT` / `BOT_REDIS_HEALTH_CHECK_INTERVAL` | Redis 网络超时与健康检查 | 是 |
| `BOT_NETEASE_BASE_URL` | 网易云 API 地址 | 是 |
| `BOT_WEB_HOST` / `BOT_WEB_PORT` | Web 播放器监听；Compose 中固定为 `0.0.0.0:8080` | 固定注入 |
| `BOT_WEB_ADMIN_PATH` | 覆盖 `web_player.admin_path` 自定义管理后台路径前缀（如 `/ops-9f3k2m`） | 是 |
| `BOT_WEB_TRUSTED_PROXY_CIDRS` | 逗号分隔的可信反向代理 CIDR；Compose 根据两个 Nginx IP 生成 | 固定注入 |
| `BOT_OOPZ_PROXY` | Oopz 代理地址 | 是 |
| `BOT_PLUGINS_DIR` | 覆盖 `plugin_market.plugins_dir`，指定云端与本地插件加载目录 | 是 |
| `BOT_PLUGIN_MARKET_PROXY` | 覆盖 `plugin_market.proxy`，指定插件市场专用代理 | 是 |
| `BOT_PLUGIN_MARKET_MIRROR` | 覆盖 `plugin_market.github_mirror`，指定 GitHub 镜像加速前缀 | 是 |
| `OOPZ_PHONE` / `OOPZ_PASSWORD` | 启动及 HTTP/WS 认证失效时自动刷新 Oopz 凭据；两项分别优先于 `oopz.login_phone` / `login_password` | 否 |
| `BOT_CHROMIUM_EXECUTABLE_PATH` / `CHROME_BIN` | 指定语音 Playwright 后端使用的 Chromium 路径，前者优先；未设置时使用 Playwright 默认浏览器 | 否 |
| `CHROME_PATH` | 仅用于 Windows 语音推流的 Selenium Chrome 回退；在 webdriver-manager 和 Selenium Manager 的默认 Chrome 尝试均失败后才使用 | 否 |
| `OOPZ_DEBUG_WS_EVENTS` | `1` / `true` / `yes` / `on`（不区分大小写）时记录收到的原始 WebSocket 事件 body；在模块导入时读取，修改后需重启 | 否 |
| `BOT_DISABLE_VOICE` | 禁用语音推流 | 是 |
| `BOT_DISABLE_AUTO_START_NETEASE` | 禁用自动启动网易云 API | 是 |
| `BOT_LOG_FILE_LEVEL` / `BOT_LOG_CONSOLE_LEVEL` | 日志文件 / 控制台级别（默认 `DEBUG` / `INFO`） | 是 |
| `ONEBOT_V11_ENABLED` | 覆盖 SDK 内置 OneBot v11 服务开关 | 否 |

`OOPZ_PASSWORD` 是账号凭据，`OOPZ_PHONE` 也属于账号身份信息；不要把它们写入
版本控制或输出到日志。`OOPZ_DEBUG_WS_EVENTS` 的原始事件可能含消息、成员等
敏感内容，只应在定位问题时短暂开启，关闭并重启后再共享经脱敏的日志。

## 插件配置

插件运行时配置位于 `config/plugins/<插件名>/config.json`。每个云端插件的安装包内自带 `schema.json` 与 `example.json`，安装后可直接在管理后台「插件 → 配置」可视化编辑；删除插件时默认保留 `config/plugins/<插件名>/config.json`，如需一并清理可在后台勾选或使用 `/removeplugin <名> --purge`。

## config/private_key.pem

RSA 私钥（PEM 格式）用于 Oopz API 请求签名。推荐通过管理后台登录自动写入；手动填写时支持 PKCS#1（`-----BEGIN RSA PRIVATE KEY-----`）和 PKCS#8（`-----BEGIN PRIVATE KEY-----`）两种格式。
