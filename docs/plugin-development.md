# 插件开发与云端仓库工作流

Oopz Bot 的插件不再放在主项目源码目录中，而是按需从云端仓库下载到 `data/plugins/`（可通过 `config/settings.yaml` 的 `plugin_market.plugins_dir` 或环境变量 `BOT_PLUGINS_DIR` 指向任意外部路径）。手工放入该目录的插件会自动识别为「本地插件」，与云端安装的插件共存。

## 1. 插件目录结构

一个标准云端插件包包含：

```text
<plugin_id>/
├── __init__.py          # 插件入口（必须定义 BotModule 子类）
├── plugin.json          # 元数据、版本、Bot 最低版本、依赖与动态 UI 声明
├── schema.json          # 打包时自动导出，供未加载时渲染后台配置表单
├── assets/              # 可选：静态网页或预编译动态后台 ESM 模块
│   └── admin/
│       └── index.mjs    # 可选：管理后台动态加载的前端页面模块
└── ...                  # 插件私有业务模块
```

## 2. 插件 Python SDK

主程序提供统一的插件 SDK 入口，无需在插件仓库重复造轮子：

- 推荐统一导入：`from plugin_host.sdk import BotModule, PluginCommandCapabilities, PluginCommandMixin, PluginConfig, PluginConfigField, PluginConfigSpec, PluginHelpTopic, PluginMetadata, IntervalWorker, JsonHttpClient, HeadlessBrowser, ManagedHttpClient, get_logger, Msg`
- 兼容说明：已发布旧插件中的 `domain.plugins.*` / `infrastructure.*` / `interfaces.web.*` 路径由插件加载器在运行时按需转发，新插件统一使用 `plugin_host.sdk`。

基本约定：

1. 同时继承 `PluginCommandMixin` 和 `BotModule`；
2. 实现 `metadata`、`command_capabilities`，按需实现 `config_spec` 和 `help_topics`；
3. `on_load`、`on_config_reload`、`on_disable`、`on_unload` 与命令入口必须为 `async def`（加载器会拒绝同步插件）；
4. 加载器会自动维护虚拟命名空间包 `plugins`，插件内部可正常使用相对导入或 `plugins.<plugin_id>`；卸载或热升级时会自动清理 `plugins.<plugin_id>.*` 及 `private_modules` 模块缓存。

## 3. 清单 `plugin.json` 与依赖声明

```json
{
  "id": "demo_plugin",
  "name": "示例插件",
  "version": "1.0.0",
  "description": "插件简介",
  "author": "Oopzbot",
  "min_bot_version": "1.0.0",
  "ui_api_version": 1,
  "python_dependencies": ["aiohttp>=3.11"],
  "tags": ["工具"],
  "commands": ["/demo", "@bot demo"],
  "has_admin_ui": false
}
```

- Bot **不会**在运行期隐式执行 `pip install`。`python_dependencies` 会在安装前与加载前通过 `importlib.metadata` 严格校验，缺包直接报错并列出缺失依赖名。
- `min_bot_version` 与 `ui_api_version` 不满足时直接拒绝加载并给出清晰提示。

## 4. 动态管理后台前端页面

带后台管理页面的插件彻底独立于主仓库 `ui/`：

1. 插件后端通过 `host.register_web(router, admin_nav=AdminNavItem(..., ui_module="/admin/api/plugins/<id>/ui/index.mjs", ui_api_version=1, plugin_name="<id>", plugin_version=self.metadata.version))` 注册导航。
2. 主后台通过 `GET /admin/api/plugins/{name}/ui/{file_path:path}` 安全托管插件目录 `assets/admin/` 下的预编译 ESM 文件（自动受登录鉴权保护并兼容自定义 `admin_path`）。
3. 主后台在 `window.__OOPZ_ADMIN_HOST__` 暴露共享 React、Framer Motion、`apiReq`、`useApp` 与通用 UI 组件（`EdButton`、`SlideSheet`、`AnimatedNumber` 等），插件前端在云端仓库打包为轻量 ESM 模块，由主后台按需动态 `import()` 并包裹 `ErrorBoundary` 隔离崩溃。

## 5. 配置与脚手架

- 用户运行时配置统一保存在 `config/plugins/<插件名>/config.json`（不进 Git）。
- 管理后台读取配置表单 Schema 时，已加载插件直接从 `config_spec` 运行时动态生成，未加载插件自动读取包内 `schema.json`。
- 快速在本地生成插件开发骨架：

```bash
python tools/create_plugin_scaffold.py demo_plugin --description "示例插件" --slash-command /demo
```

## 6. 云端仓库打包与发布

官方云端仓库（`tangqingfeng7/Oopzbot-plugins`）使用 `scripts/build_registry.py` 和 GitHub Actions 自动完成：

1. 编译插件动态后台 ESM 模块（`admin-ui/`）与独立客户端（如 `screen_share/client/`）；
2. 运行插件单元测试；
3. 自动导出每个插件的 `schema.json` / `example.json`，打包 `<id>-<version>.zip` 并计算 SHA-256；
4. 生成汇总 `registry.json` 并发布到 GitHub Latest Release。
