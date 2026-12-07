# src 目录说明

`src` 按职责分成四个目录，外层调用内层，避免循环依赖：

- `domain/`：纯业务规则、数据结构和插件接口定义（`community/`、`playback/`、`plugins/`、`routing/`）
- `application/`：启动组装和主要业务流程（`bootstrap.py`、`runtime.py`、`lifecycle/`、`services/`）
- `infrastructure/`：具体对接外部服务和底层工具：
  - `config/`：配置读写、域配置、路径、日志和常用常量。
  - `storage/`：SQLite 持久连接、表结构升级和 OneBot 数据迁移。
  - `redis/`：Redis 客户端、连不上时切内存兜底、音乐队列和键名定义。
  - `http/`：统一异步 HTTP 客户端、代理设置和远端拉取安全检查。
  - `runtime/`：Bot 运行状态、缓存、消息分发和插件加载管理。
  - `oopz/`：OOPZ 连接、发消息、名称缓存、在玩状态和语音推流浏览器。
  - `music/`：网易云/QQ/B站音乐平台接口、语音推流、播放引擎和点歌调度。
- `interfaces/`：对外入口：
  - `bot/`：接收和处理频道里的消息和命令。
  - `web/`：Web 播放器和后台管理的 FastAPI 接口与页面（前端代码在根目录 `ui/`）。

插件按需从云端下载或手工放入 `data/plugins/`（可通过 `plugin_market.plugins_dir` 或 `BOT_PLUGINS_DIR` 指定目录），插件配置与说明文件放在 `config/plugins/`。
