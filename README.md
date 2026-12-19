# MoviePilot-Plugins

MoviePilot V3 插件市场仓库（自定义插件源）。

## 插件列表

| 插件 | 版本 | 说明 |
| --- | --- | --- |
| [刷流辅种联动清理](plugins.v3/seedlinkcleaner/README.md) | v1.9.1 | 监控站点刷流插件对刷流种子的删除行为，自动清理因该刷流种子而被 IYUU 自动辅种下载进下载器的辅种种子，避免假做种种子残留与原种被重复下载；清理前读取辅种种子累计上传量统计辅种刷出流量，每轮回收「只有辅种、刷流已消失」的孤儿异常种子。 |

## 安装

MoviePilot V3 → 设置 → 插件市场 → 自定义插件源 → 添加本仓库地址：

```
https://github.com/389377616/MoviePilot-Plugins
```

市场中点击安装即可。插件要求 MoviePilot `v3.0.0+`。
