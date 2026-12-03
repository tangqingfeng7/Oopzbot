# 插件配置目录

这个目录只保存用户自己的插件运行时配置，不再存放插件源码和静态模板文件：

- `<插件名>/config.json`：真实运行时配置（已加入 `.gitignore`，不提交）

## 插件从哪来？

所有官方插件都托管在独立的云端插件仓库（默认 `tangqingfeng7/Oopzbot-plugins`），通过以下任一方式按需下载到 `data/plugins/`（可通过 `config/settings.yaml` 的 `plugin_market.plugins_dir` 或环境变量 `BOT_PLUGINS_DIR` 修改到任意外部路径）：

- 管理后台「插件 → 插件市场」一键安装 / 升级 / 删除
- 频道管理员命令：`/pluginmarket`、`/installplugin <插件名>`、`/updateplugin <插件名|all>`、`/removeplugin <插件名>`

删除插件时默认会保留这里的 `config.json`，下次重装直接复用；只有明确勾选“同时清理配置文件”或附加 `--purge` 时才会删除。

## 配置表单 Schema

管理后台编辑插件配置时，会自动从已加载插件的 `config_spec` 动态生成表单结构（未加载时读取插件包自带的 `schema.json`），无需再在主仓库维护静态 `schema.json` / `example.json`。

## 延伸文档

- [插件开发与云端仓库工作流](../../docs/plugin-development.md)
