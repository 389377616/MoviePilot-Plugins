# AGENTS.md — 协作者须知

本仓库是 **MoviePilot V3 插件市场仓库**（自定义插件源），不是任何其他宿主平台的插件仓库。
所有协作者（含 AI 助手）动手前先读本文件。

## 仓库定位

- 仓库：https://github.com/389377616/MoviePilot-Plugins（GitHub 账号 389377616）
- 宿主：MoviePilot V3（`>=3.0.0`）。插件目录 `plugins.v3/<插件名>/`，主类即插件名，索引键同插件名。
- 唯一插件：SeedLinkCleaner（刷流辅种联动清理），当前 v1.9.0，main 分支 HEAD 6ffeb29。
- 本地工作区：`E:\MoviePilot-Plugins`。

## 发版固定流程（每次迭代照此执行）

1. 改 `plugins.v3/seedlinkcleaner/__init__.py`
2. 同步 `package.v3.json`：三处版本号必须一致（`plugin_version` / 索引 `version` / `history` 顶部新增条目）
3. 更新插件 README 与仓库根 README 的版本/说明
4. `python -m compileall plugins.v3/seedlinkcleaner` 通过
5. `python tests/v3/seedlinkcleaner/test_plugin.py` 全绿（当前 25 用例，桩模块注入 app.* 宿主依赖）
6. `git add` 相关文件 + commit
7. `Compress-Archive` 打 zip 到 `.ref/`；同时打不带版本名的 tgz（`seedlinkcleaner.tgz`，直链安装地址 `https://github.com/389377616/MoviePilot-Plugins/releases/latest/download/seedlinkcleaner.tgz`）
8. `git -c http.proxy=http://127.0.0.1:7890 push`（代理端口以本机实际监听为准，remote 已内嵌 PAT）
9. 用 Python urllib 走同一代理创建 GitHub Release：Tag 格式 `SeedLinkCleaner_v版本号`，资产含版本 zip + 不带版本名 tgz

## 硬性约束

- 改 JSON/配置文件禁用 PowerShell `Set-Content -Encoding UTF8`（写 BOM 会让宿主解析器崩溃），一律用 write/edit 工具
- 识别规则：标签含「刷流」识别刷流种子，标签含「辅种」识别辅种种子；「已整理」等订阅标签不含「辅种」不误伤
- 清理双条件：辅种关键词标签 + 标题与已删除刷流种子匹配，防误删
- 默认只监控 qBittorrent（Tr 无标签功能）；老配置 downloaders 仍兼容
- 观察映射 30 天自动过期；cross_present 每轮刷新
- 本地 `dsh-narrator-fork/`、`E:\an\github-token` 等与本仓库无关，禁止纳入 git、禁止改动
