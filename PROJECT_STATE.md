# PROJECT_STATE.md — 项目现状（截至 2026-12-19）

## 仓库

- 地址：https://github.com/389377616/MoviePilot-Plugins（账号 389377616）
- 分支：main；HEAD `bedb948`（v1.9.1 已推送，git push a52454b..bedb948 成功）
- 最新 Release：`SeedLinkCleaner_v1.9.1`（id=489316290，资产 seedlinkcleaner_v1.9.1.zip 13763 bytes + seedlinkcleaner.tgz 48547 bytes，直链安装 https://github.com/389377616/MoviePilot-Plugins/releases/latest/download/seedlinkcleaner.tgz）
- 推送链路：git 走代理 `http://127.0.0.1:7890`（remote 已内嵌 PAT；交接文档写的 7897 已失效）；GitHub API/Release 走 Python urllib 走同一代理（PowerShell HTTPS 全断）
- 本机代理实际监听 7890 端口；GitHub API 未认证会 403 限流，须带 PAT

## 插件现状：SeedLinkCleaner v1.9.1

- 定位：监控刷流种子（标签含「刷流」）被站点删除的增量行为，自动清理因该刷流种子被 IYUU 自动辅种下载进下载器的辅种种子（标签含「辅种」+ 标题匹配双条件）。
- 配置项：启用 / 试运行 / 扫描间隔 / 刷流关键词 / 辅种关键词 / 保护未完成 / 删文件 / 通知 / 立即运行一次 / 数据重置（双开关同开=先清后扫）。
- 详情页：今日删除刷流种子 / 今日清理辅种种子 / 今日辅种刷出流量 / 辅种累计刷出流量 / 监控刷流种子 / 监控辅种种子六卡片 + 监控种子列表（刷流深色行 + 辅种橙色缩进子行，全量标题不截断）+ 清理事件表（含刷出流量列，孤儿事件 brush_title 标「（孤儿回收：只有辅种，刷流伙伴已消失）」）+ 配对历史表。
- 数据结构：watch_states（监控基线）、link_map（配对映射，cross 条目为 dict 含 hash/title/tags/uploaded）、cross_present（当前在场配对）、events（清理日志，含 cross_uploaded）、cross_count、uploaded_total（累计辅种刷出流量字节）。
- 孤儿回收：每轮扫描复查「只有辅种、刷流伙伴已确认消失」的异常种子（辅种晚到/上轮失败/受保护后完成三种成因），判定与联动清理一致（标签+标题匹配防误删）；未完成受保护只提示；孤儿删除流量计入累计。
- 观察映射 30 天自动过期；cross_present 每轮刷新；辅种数量按当前在场统计。
- 测试：`tests/v3/seedlinkcleaner/test_plugin.py` 28/28 通过（桩模块注入 app.* 宿主依赖）；`python -m compileall plugins.v3/seedlinkcleaner` 通过。

## 本地环境注意

- 改 JSON/配置禁用 PowerShell `Set-Content -Encoding UTF8`（BOM 会导致解析器崩溃），用 write/edit 工具。
- `.ref/` 存放各版本 zip 产物；`dsh-narrator-fork/`、`_narrator-fork-install.cmd` 等为无关本地文件，不纳入 git。
- GitHub PAT 位置：`E:\an\github-token`（本机凭据，勿入库）。

## 待办

- 下次发版补不带版本名的 tgz 资产（规则 efae7434，v1.8.2 只发了 zip）。
