# TASKS.md — 任务清单

## 进行中

- （无）SeedLinkCleaner v1.9.1 已完整交付（推送+Release+测试全绿），等待用户新需求（UI 调整 / 新功能）。

## 待办

- [x] ~~下次发版补 tgz 资产（规则 efae7434）~~：v1.9.0 起 Release 均含 seedlinkcleaner.tgz，直链安装地址 https://github.com/389377616/MoviePilot-Plugins/releases/latest/download/seedlinkcleaner.tgz 已生效。
- [ ] 用户提新需求后按固定流程执行：改 `__init__.py` → 同步 package.v3.json 三处版本号 → README → compileall + 测试全绿 → commit → zip+tzg 打包 `.ref/` → git push（代理 127.0.0.1:7890）→ Python urllib 建 Release（Tag `SeedLinkCleaner_v版本号`，zip + tgz 两资产）。

## 已完成（近期）

- v1.9.1 孤儿辅种种子回收：每轮复查「只有辅种、刷流伙伴已消失」的异常种子（晚到/上轮失败/受保护后完成），通知与事件带异常种子清单，孤儿流量计入累计
- v1.9.0 辅种刷出流量统计：删除前读取辅种种子累计上传量，事件记录单条流量与累计总量，详情页与仪表板加今日/累计流量卡片，故事件表加刷出流量列
- v1.8.2 监控种子列表标题完整显示（去 40 字符截断），Release 已建
- v1.8.1 辅种子行去前缀，改橙色文字+缩进区分层级
- v1.8.0 监控列表重做（全量显示、辅种数量列、刷流下挂辅种子行、去下载器选择）
- v1.7.0~v1.6.0 详情页监控列表、识别关键词简化
- v1.5.x 配对列表站点提取（标签优先）
- v1.4.x 立即运行一次/数据重置双开关（先清后扫）
- v1.3.0~v1.2.0 配对列表、监控辅种种子卡片
- v1.1.0~v1.0.0 标签配置自检、README、Release 分发链路
