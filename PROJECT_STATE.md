# PROJECT_STATE.md — 项目现状（截至 2026-12-19）

## 仓库

- 地址：https://github.com/389377616/MoviePilot-Plugins（账号 389377616）
- 分支：main；HEAD `b61e76a`（v1.8.2 已推送，git push 501b3f2..b61e76a 成功）
- 最新 Release：`SeedLinkCleaner_v1.8.2`（id=480711048，zip 资产 15091 bytes）
- 推送链路：git 走代理 `http://127.0.0.1:7890`（remote 已内嵌 PAT；交接文档写的 7897 已失效）；GitHub API/Release 走 Python urllib 走同一代理（PowerShell HTTPS 全断）
- 本机代理实际监听 7890 端口；GitHub API 未认证会 403 限流，须带 PAT

## 插件现状：SeedLinkCleaner v1.8.2

- 定位：监控刷流种子（标签含「刷流」）被站点删除的增量行为，自动清理因该刷流种子被 IYUU 自动辅种下载进下载器的辅种种子（标签含「辅种」+ 标题匹配双条件）。
- 配置项：启用 / 试运行 / 扫描间隔 / 刷流关键词 / 辅种关键词 / 保护未完成 / 删文件 / 通知 / 立即运行一次 / 数据重置（双开关同开=先清后扫）。
- 详情页：四统计卡片 + 监控种子列表（刷流深色行 + 辅种橙色缩进子行，全量标题不截断）+ 清理事件表 + 配对历史表。
- 数据结构：watch_states（监控基线）、link_map（配对映射，cross 条目为 dict 含 hash/title/tags）、cross_present（当前在场配对）、events（清理日志）、cross_count。
- 观察映射 30 天自动过期；cross_present 每轮刷新；辅种数量按当前在场统计。
- 测试：`tests/v3/seedlinkcleaner/test_plugin.py` 20/20 通过（桩模块注入 app.* 宿主依赖）；`python -m compileall plugins.v3/seedlinkcleaner` 通过。

## 本地环境注意

- 改 JSON/配置禁用 PowerShell `Set-Content -Encoding UTF8`（BOM 会导致解析器崩溃），用 write/edit 工具。
- `.ref/` 存放各版本 zip 产物；`dsh-narrator-fork/`、`_narrator-fork-install.cmd` 等为无关本地文件，不纳入 git。
- GitHub PAT 位置：`E:\an\github-token`（本机凭据，勿入库）。

## 待办

- 下次发版补不带版本名的 tgz 资产（规则 efae7434，v1.8.2 只发了 zip）。
