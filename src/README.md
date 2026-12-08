# src 目录说明

`src` 按业务模块平铺为 8 个顶级包，避免多层目录嵌套：

- `app/`：启动入口组装、Oopz 会话生命周期、任务托管、网易云进程拉起、消息分发与优雅关停。
- `core/`：配置读写（`settings.yaml` / `private_key.pem`）、多域配置、路径、日志、文件原子写与常量。
- `storage/`：SQLite 持久连接、OneBot 数据迁移、Redis 客户端与内存降级、音乐队列、统一 HTTP 客户端、代理与安全远端抓取。
- `oopz/`：Oopz 发送网关、连接探活、凭据保存、名称解析、在玩状态与语音推流浏览器（含 `assets/voice/agora_player.html`）。
- `music/`：网易云/QQ/B站音乐源、播放引擎、音频推流、点歌调度、多域队列控制与 Web 播放指令。
- `bot/`：命令入口、路由与权限、成员/角色管理、新人进退域通知、私信入域邀请、帮助/选歌/系统体检与自动撤回。
- `plugin_host/`：插件基类与配置规范、插件统一 SDK（`plugin_host.sdk`）、加载器、注册表、云端插件市场、脚手架与聊天管理服务。
- `web/`：FastAPI 应用、Web 播放器（`/api/*` 与 SSE）、鉴权限流、插件路由托管与管理后台（`web/admin/` 按业务资源平铺）。

业务插件按需从云端下载或手工放入 `data/plugins/`（可通过 `plugin_market.plugins_dir` 或 `BOT_PLUGINS_DIR` 指定目录），运行时挂在虚拟命名空间 `plugins.<插件名>` 下；插件配置存放在 `config/plugins/`。
