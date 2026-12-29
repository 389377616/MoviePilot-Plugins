"""刷流辅种联动清理插件。

监控下载器中「刷流种子」（带刷流标签，由站点刷流插件下载并托管）的消失行为：
刷流种子被删除（分享率达标、做种时间到、动态删种等触发刷流插件删种）时，
自动找出因该刷流种子而被 IYUU 自动辅种插件下载进下载器的「辅种种子」
（带辅种标签），一并删除，避免假做种种子残留、以及 IYUU 插件把原种
从原站点重新下载回来的问题。

设计要点：
- 刷流插件删种后不会发出任何事件，因此本插件按周期扫描下载器，
  用「上一轮存在、本轮消失」的差量检测刷流种子被删除；
- 刷流种子与辅种种子的关联优先使用插件自己积累的观察映射
  （刷流种子 hash -> 辅种种子 hash），映射不足时按标题匹配兜底；
- 删除对象必须同时满足：带辅种标签 + 标题与已删除刷流种子匹配，双重条件防误删；
- 默认试运行（只记录不删除），确认日志无误后再关闭试运行真正删除。
"""

import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel

from app import schemas
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper

# 观察映射保留天数
_LINK_KEEP_DAYS = 30
# 观察映射最大条数
_LINK_MAX_ENTRIES = 1000
# 差量快照中单个下载器保留的最长天数（超过未再见的刷流种子从快照移除）
_SNAPSHOT_KEEP_DAYS = 30
# 事件日志保留条数
_MAX_EVENTS = 200
# 字节数转 GB 的除数
_GB = 1024 ** 3
# 标题归一化：去掉【站点】/[站点]/（站点）等括注段
_BRACKET_PATTERN = re.compile(r"[【\[][^】\]]*[】\]]|[（(][^）)]*[）)]")
# 标题模式
NAME_MODES = ("exact", "normalized", "loose")
# 标题中的站点标记：【M-Team】 / [HDS] / （某站） / (site)，可出现在标题任意位置
_SITE_PATTERN = re.compile(
    r"【([^】]+)】|\[([^\]]+)\]|（([^）]+)）|\(([^)]+)\)"
)


def extract_site(title: str) -> str:
    """从标题中的站点标记提取站点名，无标记时返回空字符串。"""
    match = _SITE_PATTERN.search(title or "")
    if not match:
        return ""
    return next((group for group in match.groups() if group), "")


def extract_site_from_tags(tags: List[str], site_names: List[str] = (), brush_prefix: str = "刷流") -> str:
    """从标签提取站点名：优先精确匹配站点名单（辅种种子的站点名标签），
    其次取刷流标签的站点后缀（刷流-XX 中的 XX）；都取不到返回空字符串。"""
    for tag in tags:
        if tag in site_names:
            return tag
    if brush_prefix:
        prefix = brush_prefix + "-"
        for tag in tags:
            if tag.startswith(prefix) and len(tag) > len(prefix):
                return tag[len(prefix):]
    return ""


def normalize_title(title: str) -> str:
    """归一化种子标题：去括注段、去分隔符、转小写，用于宽松匹配。"""
    text = (title or "").strip().lower()
    text = _BRACKET_PATTERN.sub(" ", text)
    text = re.sub(r"[^\w]+", "", text, flags=re.UNICODE)
    return text


def titles_match(title_a: str, title_b: str, mode: str) -> bool:
    """按配置的匹配模式判断两个标题是否视为同一内容。"""
    if not title_a or not title_b:
        return False
    if mode == "exact":
        return title_a.strip().lower() == title_b.strip().lower()
    if mode == "loose":
        a, b = normalize_title(title_a), normalize_title(title_b)
        return bool(a) and bool(b) and (a in b or b in a)
    a, b = normalize_title(title_a), normalize_title(title_b)
    return bool(a) and bool(b) and a == b


def torrent_hash(torrent: Any, dl_type: str) -> str:
    """读取种子 hash：qBittorrent 用 hash，Transmission 用 hashString。"""
    try:
        if dl_type == "qbittorrent":
            return str(torrent.get("hash") or "")
        return str(getattr(torrent, "hashString", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def torrent_title(torrent: Any, dl_type: str) -> str:
    """读取种子标题。"""
    try:
        if dl_type == "qbittorrent":
            return str(torrent.get("name") or "")
        return str(getattr(torrent, "name", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def torrent_tags(torrent: Any, dl_type: str) -> List[str]:
    """读取种子标签列表。"""
    try:
        if dl_type == "qbittorrent":
            raw = torrent.get("tags") or ""
            return [item.strip() for item in str(raw).split(",") if item.strip()]
        labels = getattr(torrent, "labels", None) or []
        return [str(item).strip() for item in labels if str(item).strip()]
    except Exception:  # noqa: BLE001
        return []


def torrent_progress(torrent: Any, dl_type: str) -> float:
    """读取完成度并归一为 0~1；读不到返回 -1。"""
    try:
        if dl_type == "qbittorrent":
            value = torrent.get("progress")
        else:
            value = getattr(torrent, "progress", None)
        if value is None:
            return -1.0
        number = float(value)
        return number / 100 if number > 1.5 else number
    except Exception:  # noqa: BLE001
        return -1.0


def torrent_state_text(torrent: Any, dl_type: str) -> str:
    """读取状态文本（用于展示与日志）。"""
    try:
        if dl_type == "qbittorrent":
            return str(torrent.get("state") or "")
        value = getattr(torrent, "status", None)
        return str(getattr(value, "value", value) or "")
    except Exception:  # noqa: BLE001
        return ""


def torrent_uploaded(torrent: Any, dl_type: str) -> int:
    """读取种子累计上传字节数（qBittorrent info.uploaded / Tr 的 uploaded 字段）；
    读不到或为负时返回 0。用于统计辅种种子被删除前刷出的流量。"""
    try:
        if dl_type == "qbittorrent":
            value = torrent.get("uploaded")
        else:
            value = getattr(torrent, "uploaded", None)
        if value is None:
            return 0
        number = float(value)
        return int(number) if number > 0 else 0
    except (TypeError, ValueError, AttributeError):
        return 0


def is_complete(torrent: Any, dl_type: str) -> bool:
    """判断种子是否已下载完成（做种或已完成校验）。"""
    progress = torrent_progress(torrent, dl_type)
    if progress >= 0:
        return progress >= 0.999
    state = torrent_state_text(torrent, dl_type).replace("_", " ").strip().lower()
    return state in {"seeding", "stopped", "paused", "pausedup", "stoppedup",
                     "uploading", "stalledup", "queuedup", "forcedup", "checkingup"}


def has_brush_tag(tags: List[str], keyword: str) -> bool:
    """判断种子是否带刷流标签：任一标签包含刷流关键词即命中。"""
    if not keyword:
        return False
    return any(keyword in tag for tag in tags)


def has_cross_tag(tags: List[str], keyword: str) -> bool:
    """判断种子是否带辅种标签：任一标签包含辅种关键词即命中。"""
    if not keyword:
        return False
    return any(keyword in tag for tag in tags)


class StatusData(BaseModel):
    """插件状态接口的业务数据。"""

    enabled: bool
    dry_run: bool
    downloaders: List[str]
    watched: int
    links: int
    events: int
    today_deleted: int
    today_cleaned: int
    today_uploaded: int


class EventItem(BaseModel):
    """清理事件日志条目。"""

    time: str
    downloader: str
    brush_title: str
    cross_count: int
    cross_uploaded: int
    dry_run: bool
    deleted: bool


class SeedLinkCleaner(_PluginBase):
    """刷流辅种联动清理插件。"""

    plugin_name = "刷流辅种联动清理"
    plugin_desc = ("监控刷流种子被站点刷流插件删除的差量行为，"
                   "自动找出因该刷流种子而被 IYUU 自动辅种下载的辅种种子并一并删除，"
                   "避免假做种种子残留与原种被重复下载。")
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.9.2"
    plugin_author = "389377616"
    author_url = "https://github.com/389377616"
    plugin_config_prefix = "seedlinkcleaner_"
    plugin_order = 22
    auth_level = 2

    _enabled: bool = False
    _downloaders: List[str] = []
    _check_interval: int = 5
    _brush_keyword: str = "刷流"
    _cross_keyword: str = "辅种"
    _dry_run: bool = True
    _delete_files: bool = True
    _protect_downloading: bool = True
    _notify: bool = True
    _onlyonce: bool = False
    _reset: bool = False

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置并建立本次运行状态；允许重复调用。"""
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._downloaders = [str(name) for name in (config.get("downloaders") or []) if name]
        self._check_interval = self.__bounded_int(config.get("check_interval"), 5, 1, 1440)
        self._brush_keyword = str(config.get("brush_keyword") or "刷流").strip()
        self._cross_keyword = str(config.get("cross_keyword") or "辅种").strip()
        self._dry_run = bool(config.get("dry_run", True))
        self._delete_files = bool(config.get("delete_files", True))
        self._protect_downloading = bool(config.get("protect_downloading", True))
        self._notify = bool(config.get("notify", True))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._reset = bool(config.get("reset", False))
        if self._onlyonce and self._reset:
            # 两个开关同时开启：先同步清空数据（数据重置），再延迟安排扫描（立即运行一次），
            # 保证扫描一定发生在清空之后，用干净账本重建基线
            self.__reset_runtime_data(config)
            self.__schedule_once_run(config)
        else:
            if self._onlyonce:
                # 立即运行一次：交给宿主调度器延迟执行，随后把开关复位为关
                self.__schedule_once_run(config)
            if self._reset:
                # 数据重置：清空扫到的全部种子记录，下次扫描重新建立基线，随后复位开关
                self.__reset_runtime_data(config)

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """注册远程命令：立即执行一轮联动清理。"""
        return [
            {
                "cmd": "/seedlink_cleaner",
                "event": EventType.PluginAction,
                "desc": "立即执行刷流辅种联动清理",
                "category": "插件命令",
                "data": {"action": "seedlinkcleaner_run"},
            }
        ]

    @eventmanager.register(EventType.PluginAction)
    def run_command(self, event: Event) -> None:
        """响应远程命令并推送本轮清理汇总。"""
        if not event or not isinstance(event.event_data, dict):
            return
        if event.event_data.get("action") != "seedlinkcleaner_run":
            return
        summary = self.scan()
        self.post_message(
            channel=event.event_data.get("channel"),
            title="刷流辅种联动清理",
            text=summary,
            userid=event.event_data.get("user"),
        )

    def get_api(self) -> List[Dict[str, Any]]:
        """注册插件 API：手动执行、状态与日志查询。"""
        return [
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即执行一轮联动清理",
                "response_model": schemas.Response[Dict[str, str]],
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询插件状态",
                "response_model": schemas.Response[StatusData],
            },
            {
                "path": "/log",
                "endpoint": self.api_log,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询最近清理日志",
                "response_model": schemas.Response[List[EventItem]],
            },
        ]

    def api_run(self) -> schemas.Response:
        """手动触发一轮清理，返回汇总文本。"""
        return schemas.Response(success=True, data={"summary": self.scan()})

    def api_status(self) -> schemas.Response[StatusData]:
        """返回插件状态与统计。"""
        stats = self.__today_stats()
        return schemas.Response(
            success=True,
            data=StatusData(
                enabled=self._enabled,
                dry_run=self._dry_run,
                downloaders=self._downloaders or ["(全部下载器)"],
                watched=len(self.__load_watch_states()),
                links=len(self.__load_link_map()),
                events=len(self.__load_events()),
                today_deleted=stats["deleted"],
                today_cleaned=stats["cleaned"],
                today_uploaded=stats["uploaded"],
            ),
        )

    def api_log(self) -> schemas.Response[List[EventItem]]:
        """返回最近清理事件日志。"""
        items: List[EventItem] = []
        for entry in self.__load_events()[-50:]:
            items.append(EventItem(
                time=str(entry.get("time") or ""),
                downloader=str(entry.get("downloader") or ""),
                brush_title=str(entry.get("brush_title") or ""),
                cross_count=len(entry.get("cross") or []),
                cross_uploaded=int(entry.get("cross_uploaded") or 0),
                dry_run=bool(entry.get("dry_run")),
                deleted=bool(entry.get("deleted")),
            ))
        return schemas.Response(success=True, data=items)

    def get_service(self) -> List[Dict[str, Any]]:
        """注册周期扫描服务。"""
        if not self.get_state():
            return []
        return [
            {
                "id": f"{self.__class__.__name__}.Scan",
                "name": "刷流辅种联动清理扫描",
                "trigger": "interval",
                "func": self.scan,
                "kwargs": {"minutes": self._check_interval},
            }
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回配置页面与默认配置。"""
        downloader_items = [
            {"title": name, "value": name}
            for name in (DownloaderHelper().get_configs() or {}).keys()
        ]
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "enabled", "label": "启用插件"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "dry_run", "label": "试运行（只记录不删除）",
                                               "hint": "首次使用保持开启，确认日志无误后关闭",
                                               "persistentHint": True}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "check_interval", "label": "扫描间隔(分钟)",
                                               "placeholder": "5"}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "onlyonce", "label": "立即运行一次",
                                               "hint": "勾选后保存配置立即运行一轮，运行完自动关闭本开关",
                                               "persistentHint": True}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "reset", "label": "数据重置",
                                               "hint": "勾选后保存配置清空扫到的全部种子记录，下次扫描重新建立基线，运行完自动关闭本开关",
                                               "persistentHint": True}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "notify", "label": "发送通知"}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "brush_keyword", "label": "刷流识别关键词",
                                               "placeholder": "刷流",
                                               "hint": "标签包含该词即识别为刷流种子；默认「刷流」可匹配「刷流-站点」等形态",
                                               "persistentHint": True}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "cross_keyword", "label": "辅种识别关键词",
                                               "placeholder": "辅种",
                                               "hint": "标签包含该词即识别为辅种种子；默认「辅种」，勿填「已整理」（订阅种子也有该标签）",
                                               "persistentHint": True}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "protect_downloading", "label": "保护未完成的辅种种子",
                                               "hint": "开启时只清理已下载完成的辅种种子",
                                               "persistentHint": True}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "delete_files", "label": "删除辅种种子文件",
                                               "hint": "关闭时仅从下载器移除种子任务，保留文件",
                                               "persistentHint": True}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {"component": "VAlert",
                                     "props": {"type": "info", "variant": "tonal",
                                               "text": "插件按周期扫描下载器：带刷流标签的种子上一轮存在、本轮消失即判定为被刷流插件删除，"
                                                       "再按「辅种标签 + 标题匹配」找出因它而被 IYUU 自动辅种下载的辅种种子一并删除。"
                                                       "删除对象必须同时带辅种标签且标题匹配，双条件防误删。"
                                                       "首次使用请保持试运行开启，在详情页/日志确认命中正确后再关闭试运行。"}}
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "dry_run": True,
            "check_interval": 5,
            "downloaders": [],
            "brush_keyword": "刷流",
            "cross_keyword": "辅种",
            "delete_files": True,
            "protect_downloading": True,
            "notify": True,
            "onlyonce": False,
            "reset": False,
        }

    def get_page(self) -> List[dict]:
        """返回插件详情页：状态提示 + 最近清理日志。"""
        if not self._enabled:
            return [
                {"component": "VAlert",
                 "props": {"type": "warning", "variant": "tonal",
                           "text": "插件未启用，请先在配置中启用。"}}
            ]
        events = self.__load_events()
        today = self.__today_stats()
        cumulative = self.__load_uploaded_total()
        content: List[dict] = [
            {
                "component": "VRow",
                "content": [
                    self.__card("今日删除刷流种子", str(today["deleted"]), "mdi-delete-outline", 4, 2),
                    self.__card("今日清理辅种种子", str(today["cleaned"]), "mdi-playlist-remove", 4, 2),
                    self.__card("今日辅种刷出流量", f"{today['uploaded'] / _GB:.2f} GB", "mdi-cloud-upload-outline", 4, 2),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    self.__card("辅种累计刷出流量", f"{cumulative / _GB:.2f} GB", "mdi-cloud-outline", 4, 2),
                    self.__card("监控刷流种子", str(self.__watched_seed_count()), "mdi-database-check", 4, 2),
                    self.__card("监控辅种种子", str(self.__load_cross_count()), "mdi-link-variant", 4, 2),
                ],
            },
        ]
        mode_text = "试运行（只记录不删除）" if self._dry_run else "正式删除"
        content.append(
            {
                "component": "VAlert",
                "props": {"type": "info" if self._dry_run else "success", "variant": "tonal",
                          "text": f"当前模式：{mode_text}。刷流种子消失后，命中「辅种关键词 + 标题匹配」的辅种种子会被记录"
                                  f"{'并删除' if not self._dry_run else '待确认后删除'}。"
                                  f"辅种种子删除前会读取其累计上传量，全部累计后共刷出流量 {cumulative / _GB:.2f} GB。"},
            }
        )
        # 监控中的种子列表：刷流种子行 + 其名下当前在场的辅种种子子行（缩进样式区分），全量显示
        watch_states = self.__load_watch_states()
        cross_present = self.__load_cross_present()
        rows: List[dict] = []
        for downloader, hashes in watch_states.items():
            if not isinstance(hashes, dict):
                continue
            for info_hash, record in hashes.items():
                if not isinstance(record, dict):
                    continue
                brush_site = extract_site_from_tags(
                    record.get("tags") or [], [], self._brush_keyword
                ) or extract_site(str(record.get("title") or ""))
                present = cross_present.get(info_hash) or []
                rows.append({
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(record.get("title") or "")},
                        {"component": "td", "text": brush_site or "—"},
                        {"component": "td", "text": str(len(present))},
                    ],
                })
                # 该刷流种子名下的辅种种子直接列在下方，缩进 + 文字颜色区分
                site_names = self.__site_names()
                for item in present:
                    cross_title = str(item.get("title") or "")
                    cross_site = extract_site_from_tags(
                        item.get("tags") or [], site_names
                    ) or extract_site(cross_title)
                    rows.append({
                        "component": "tr",
                        "props": {"class": "ml-6 pl-4"},
                        "content": [
                            {"component": "td",
                             "props": {"class": "text-warning"},
                             "text": cross_title},
                            {"component": "td",
                             "props": {"class": "text-warning"},
                             "text": cross_site or "—"},
                            {"component": "td",
                             "props": {"class": "text-warning"},
                             "text": "1"},
                        ],
                    })
        if rows:
            content.append(
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "mt-3"},
                    "content": [
                        {"component": "VCardTitle",
                         "text": f"监控中的种子（{self.__watched_seed_count()} 个刷流种子）"},
                        {"component": "VTable", "props": {"density": "compact", "hover": True},
                         "content": [
                             {"component": "thead",
                              "content": [{"component": "tr",
                                          "content": [{"component": "th", "text": text}
                                                      for text in ("种子", "站点", "辅种数量")]}]},
                             {"component": "tbody", "content": rows},
                         ]},
                    ],
                }
            )
        if not events:
            content.append(
                {"component": "VAlert",
                 "props": {"type": "info", "variant": "tonal", "text": "暂无清理事件。刷流种子被删除后这里会记录命中情况。"}}
            )
            return content
        rows: List[dict] = []
        for entry in reversed(events[-30:]):
            cross_list = "、".join(
                f"{item.get('downloader')}/{str(item.get('title') or '')[:24]}" for item in (entry.get("cross") or [])[:3]
            )
            event_uploaded = int(entry.get("cross_uploaded") or 0)
            traffic_text = f"{event_uploaded / _GB:.2f} GB" if event_uploaded > 0 else "—"
            rows.append({
                "component": "tr",
                "content": [
                    {"component": "td", "text": str(entry.get("time") or "")[5:16]},
                    {"component": "td", "text": str(entry.get("brush_title") or "")[:40]},
                    {"component": "td", "text": cross_list or "无关联辅种种子"},
                    {"component": "td", "text": traffic_text},
                    {"component": "td",
                     "text": ("试运行记录" if entry.get("dry_run") else ("已删除" if entry.get("deleted") else "未命中"))},
                ],
            })
        content.append(
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mt-3"},
                "content": [
                    {"component": "VCardTitle", "text": "最近清理事件"},
                    {"component": "VTable", "props": {"density": "compact", "hover": True},
                     "content": [
                         {"component": "thead",
                          "content": [{"component": "tr",
                                       "content": [{"component": "th", "text": text}
                                                   for text in ("时间", "刷流种子", "关联辅种种子", "刷出流量", "结果")]}]},
                         {"component": "tbody", "content": rows},
                     ]},
                ],
            }
        )
        # 刷流种子 ↔ 辅种种子配对列表：每个刷流种子名下挂的各站点辅种种子
        # 站点来源：标签优先（刷流-XX 后缀 / 站点名标签），标题标记兜底
        site_names = self.__site_names()
        link_map = self.__load_link_map()
        pair_rows: List[dict] = []
        for brush_hash, entry in sorted(
            link_map.items(),
            key=lambda item: float(item[1].get("last_seen") or 0),
            reverse=True,
        ):
            brush_site = extract_site_from_tags(
                entry.get("brush_tags") or [], site_names, "刷流"
            ) or extract_site(str(entry.get("title") or ""))
            cross_items: List[str] = []
            for downloader, items in (entry.get("cross") or {}).items():
                for item in items:
                    cross_title = str(item.get("title") or "")
                    cross_site = extract_site_from_tags(
                        item.get("tags") or [], site_names
                    ) or extract_site(cross_title)
                    label = (
                        f"{cross_site} {cross_title[:20]}"
                        if cross_site else f"{downloader}/{cross_title[:24]}"
                    )
                    if label not in cross_items:
                        cross_items.append(label)
            if not cross_items:
                continue
            pair_rows.append({
                "component": "tr",
                "content": [
                    {"component": "td", "text": str(entry.get("title") or "")[:40]},
                    {"component": "td", "text": brush_site or "—"},
                    {"component": "td", "text": str(len(cross_items))},
                    {"component": "td", "text": "、".join(cross_items[:6])},
                ],
            })
        if pair_rows:
            content.append(
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "mt-3"},
                    "content": [
                        {"component": "VCardTitle",
                         "text": f"刷流种子 ↔ 辅种种子配对（{len(pair_rows)} 个刷流种子有辅种种子）"},
                        {"component": "VTable", "props": {"density": "compact", "hover": True},
                         "content": [
                             {"component": "thead",
                              "content": [{"component": "tr",
                                           "content": [{"component": "th", "text": text}
                                                       for text in ("刷流种子", "站点", "辅种种子数", "辅种种子明细")]}]},
                             {"component": "tbody", "content": pair_rows[:30]},
                         ]},
                    ],
                }
            )
        return content

    def get_dashboard(self, key: str = "", **kwargs: Any) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        """返回首页仪表板：清理统计与最近事件。"""
        if not self.get_state():
            return None
        today = self.__today_stats()
        content: List[dict] = [
            {
                "component": "VRow",
                "content": [
                    self.__card("今日删除刷流种子", str(today["deleted"]), "mdi-delete-outline", 6, 3),
                    self.__card("今日清理辅种种子", str(today["cleaned"]), "mdi-playlist-remove", 6, 3),
                    self.__card("辅种累计刷出流量", f"{self.__load_uploaded_total() / _GB:.2f} GB", "mdi-cloud-upload-outline", 6, 3),
                    self.__card("监控刷流种子", str(self.__watched_seed_count()), "mdi-database-check", 6, 3),
                ],
            }
        ]
        recent = self.__load_events()[-1:]
        if recent:
            entry = recent[0]
            event_uploaded = int(entry.get("cross_uploaded") or 0)
            traffic_text = f"，刷出流量 {event_uploaded / _GB:.2f} GB" if event_uploaded > 0 else ""
            content.append(
                {
                    "component": "div",
                    "props": {"class": "text-caption text-medium-emphasis mt-2"},
                    "text": f"最近事件：{entry.get('time', '')[5:16]} 刷流种子「{str(entry.get('brush_title') or '')[:30]}」"
                            f"消失，命中辅种种子 {len(entry.get('cross') or [])} 个（{'试运行' if entry.get('dry_run') else '已删除'}）{traffic_text}",
                }
            )
        return (
            {"cols": 12, "sm": 6, "md": 6},
            {"title": "刷流辅种联动清理", "subtitle": "刷流种子删除后自动清理关联辅种种子", "refresh": 300, "border": True},
            content,
        )

    def stop_service(self) -> None:
        """插件不持有私有后台资源，服务由宿主统一停止；取消待执行的一次性任务；可重复调用。"""
        try:
            from app.sdk import scheduler as scheduler_sdk

            scheduler_sdk.remove_plugin_once_job(
                self.__class__.__name__,
                f"{self.__class__.__name__}.OnceRun",
            )
        except Exception:  # noqa: BLE001
            pass
        return None

    def __schedule_once_run(self, config: Dict[str, Any]) -> None:
        """保存配置时勾选「立即运行一次」，延迟几秒执行一轮扫描后自动关闭开关。"""
        try:
            from app.sdk import scheduler as scheduler_sdk

            scheduler_sdk.add_plugin_once_job(
                plugin_id=self.__class__.__name__,
                job_id=f"{self.__class__.__name__}.OnceRun",
                func=self.scan,
                name="刷流辅种联动清理立即运行",
                delay_seconds=3,
            )
        except Exception as err:  # noqa: BLE001
            logger.error(f"刷流辅种联动清理：安排立即运行失败 {err}")
        # 关闭一次性开关，下次打开配置时开关保持关闭
        config["onlyonce"] = False
        self.update_config(config)

    def __reset_runtime_data(self, config: Dict[str, Any]) -> None:
        """数据重置：清空插件扫到的全部种子记录（监控基线、配对映射、事件日志），下次扫描重新建立基线。"""
        for key in ("watch_states", "link_map", "events", "cross_count", "cross_present", "uploaded_total"):
            try:
                self.del_data(key)
            except Exception:  # noqa: BLE001
                self.save_data(key, [] if key == "events" else (0 if key == "cross_count" else {}))
        logger.info("刷流辅种联动清理：已重置扫到的全部种子信息，下次扫描将重新建立基线")
        # 复位开关，下次打开配置时开关保持关闭
        config["reset"] = False
        self.update_config(config)

    def scan(self, **kwargs: Any) -> str:
        """执行一轮扫描：检测刷流种子消失并清理关联辅种种子，返回汇总文本。"""
        if not self.get_state():
            return "插件未启用"
        try:
            return self.__run_scan()
        except Exception as err:  # noqa: BLE001
            logger.error(f"刷流辅种联动清理：扫描失败 {err}", exc_info=True)
            return f"扫描失败：{err}"

    def __run_scan(self) -> str:
        """扫描下载器并执行清理。"""
        downloader_helper = DownloaderHelper()
        services = downloader_helper.get_services()
        if not services:
            return "没有可用的下载器"
        if self._downloaders:
            selected = {name: service for name, service in services.items()
                        if name in self._downloaders}
        else:
            # 默认只监控 qBittorrent（Tr 下载器没有标签功能，刷流/辅种标签识别不适用）
            selected = {name: service for name, service in services.items()
                        if str(getattr(service, "type", "") or "") == "qbittorrent"}
            if not selected:
                selected = services
        if not selected:
            return "配置的下载器不存在"
        watch_states = self.__load_watch_states()
        link_map = self.__load_link_map()
        events = self.__load_events()
        cross_seen_total = 0

        deleted_seeds: List[Dict[str, Any]] = []
        # 本轮各下载器的刷流种子与辅种种子快照，用于关联匹配
        brush_snapshot: Dict[str, Dict[str, Dict[str, Any]]] = {}
        cross_snapshot: Dict[str, Dict[str, Dict[str, Any]]] = {}

        for name, service in selected.items():
            instance = getattr(service, "instance", None)
            if instance is None or instance.is_inactive():
                logger.warning(f"刷流辅种联动清理：下载器 {name} 未连接，跳过本轮")
                continue
            torrents, error = instance.get_torrents()
            if error or torrents is None:
                logger.warning(f"刷流辅种联动清理：读取下载器 {name} 失败：{error}")
                continue
            dl_type = str(getattr(service, "type", "") or "")
            brush_now: Dict[str, Dict[str, Any]] = {}
            cross_now: Dict[str, Dict[str, Any]] = {}
            downloader_tags: Set[str] = set()
            for torrent in torrents:
                if torrent is None:
                    continue
                tags = torrent_tags(torrent, dl_type)
                downloader_tags.update(tags)
                info_hash = torrent_hash(torrent, dl_type)
                if not info_hash:
                    continue
                title = torrent_title(torrent, dl_type)
                record = {
                    "title": title,
                    "tags": tags,
                    "state": torrent_state_text(torrent, dl_type),
                    "complete": is_complete(torrent, dl_type),
                    "uploaded": torrent_uploaded(torrent, dl_type),
                }
                if has_brush_tag(tags, self._brush_keyword):
                    brush_now[info_hash] = record
                if has_cross_tag(tags, self._cross_keyword):
                    cross_now[info_hash] = record
            brush_snapshot[name] = brush_now
            cross_snapshot[name] = cross_now
            if cross_now:
                cross_seen_total += len(cross_now)

            known = watch_states.get(name) or {}
            if not known:
                # 首次见到该下载器：只建基线，不产生删除事件
                watch_states[name] = brush_now
                if not brush_now and downloader_tags:
                    logger.warning(
                        f"刷流辅种联动清理：下载器 {name} 建立基线时未发现任何带刷流关键词的种子，"
                        f"但实际观察到以下标签：{'、'.join(sorted(downloader_tags))}。"
                        "若站点刷流种子使用的是自定义关键词，请在本插件配置的「刷流识别关键词」中补充对应写法。"
                    )
                logger.info(f"刷流辅种联动清理：下载器 {name} 建立基线，监控刷流种子 {len(brush_now)} 个")
                continue
            for info_hash, record in known.items():
                if info_hash not in brush_now:
                    deleted_seeds.append({
                        "downloader": name,
                        "hash": info_hash,
                        "title": record.get("title") or "",
                        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    })
            merged = dict(brush_now)
            now_ts = time.time()
            for info_hash, record in known.items():
                if info_hash in brush_now:
                    merged[info_hash]["last_seen"] = now_ts
            watch_states[name] = merged

        # 积累观察映射：当前在种的刷流种子与同标题辅种种子建立 hash 关联
        for name, brush_now in brush_snapshot.items():
            cross_now = cross_snapshot.get(name) or {}
            for brush_hash, brush_record in brush_now.items():
                entry = link_map.setdefault(brush_hash, {
                    "title": brush_record.get("title") or "",
                    "cross": {},
                    "last_seen": time.time(),
                })
                entry["title"] = brush_record.get("title") or entry["title"]
                entry["brush_tags"] = brush_record.get("tags") or []
                entry["last_seen"] = time.time()
                targets = entry.setdefault("cross", {})
                for cross_hash, cross_record in cross_now.items():
                    if titles_match(entry["title"], cross_record.get("title") or "", "normalized"):
                        bucket = targets.setdefault(name, [])
                        if not any(
                            (item.get("hash") if isinstance(item, dict) else item) == cross_hash
                            for item in bucket
                        ):
                            bucket.append({
                                "hash": cross_hash,
                                "title": cross_record.get("title") or "",
                                "tags": cross_record.get("tags") or [],
                            })

        # 当前在场的刷流种子 ↔ 辅种种子配对（详情页展示用，只含有辅种种子的刷流种子）
        cross_present: Dict[str, List[Dict[str, Any]]] = {}
        for name, brush_now in brush_snapshot.items():
            cross_now = cross_snapshot.get(name) or {}
            for brush_hash in brush_now:
                entry = link_map.get(brush_hash)
                if not entry:
                    continue
                present: List[Dict[str, Any]] = []
                for items in (entry.get("cross") or {}).values():
                    for item in items:
                        if item.get("hash") in cross_now:
                            present.append(item)
                if present:
                    cross_present[brush_hash] = present

        # 配置自检：刷流种子已删除但全程没见过辅种种子，辅种标签配置可能与实际不符
        if deleted_seeds and cross_seen_total == 0:
            logger.warning(
                "刷流辅种联动清理：本轮刷流种子已删除，但未发现任何带辅种关键词的种子。"
                "若 IYUU 自动辅种种子使用的是自定义关键词，请在本插件配置的「辅种识别关键词」中补充对应写法。"
            )

        # 清理观察映射：只保留仍在监控或近 30 天见过的条目
        cutoff = time.time() - _LINK_KEEP_DAYS * 86400
        live_hashes: Set[str] = set()
        for brush_now in brush_snapshot.values():
            live_hashes.update(brush_now.keys())
        pruned = {key: value for key, value in link_map.items()
                  if key in live_hashes or float(value.get("last_seen") or 0) >= cutoff}
        if len(pruned) > _LINK_MAX_ENTRIES:
            ordered = sorted(pruned.items(), key=lambda item: float(item[1].get("last_seen") or 0))
            pruned = dict(ordered[-_LINK_MAX_ENTRIES:])
        link_map = pruned

        # 处理每个被删除的刷流种子
        summary_lines: List[str] = []
        cleaned_total = 0
        uploaded_total = self.__load_uploaded_total()
        deleted_total = len(deleted_seeds)
        handled_hashes: Set[str] = set()
        for seed in deleted_seeds:
            cleaned = self.__clean_cross_seeds(
                seed=seed,
                link_map=link_map,
                cross_snapshot=cross_snapshot,
            )
            cross_uploaded = sum(int(item.get("uploaded") or 0) for item in cleaned["targets"])
            event_entry = {
                "time": seed["time"],
                "downloader": seed["downloader"],
                "brush_hash": seed["hash"],
                "brush_title": seed["title"],
                "cross": cleaned["targets"],
                "cross_uploaded": cross_uploaded,
                "dry_run": self._dry_run,
                "deleted": bool(cleaned["deleted_hashes"]),
            }
            events.append(event_entry)
            if not cleaned["targets"]:
                summary_lines.append(f"刷流种子「{seed['title'][:32]}」已删除，未发现关联辅种种子")
                continue
            if not self._dry_run and cleaned["deleted_hashes"]:
                uploaded_total += cross_uploaded
            state_text = "试运行记录" if self._dry_run else f"已删除 {len(cleaned['deleted_hashes'])} 个"
            traffic_text = f"，刷出流量 {cross_uploaded / _GB:.2f} GB" if cross_uploaded > 0 else ""
            summary_lines.append(
                f"刷流种子「{seed['title'][:32]}」已删除，命中辅种种子 "
                f"{len(cleaned['targets'])} 个（{state_text}{traffic_text}）"
            )
            cleaned_total += len(cleaned["deleted_hashes"])
            handled_hashes.update(cleaned["deleted_hashes"])

        # 孤儿回收：只有辅种、刷流伙伴已确认消失的异常种子（晚到/上轮失败/受保护后完成）
        orphan_lines, orphan_targets, orphan_deleted = self.__reap_orphan_cross_seeds(
            link_map=link_map,
            brush_snapshot=brush_snapshot,
            cross_snapshot=cross_snapshot,
            handled_hashes=handled_hashes,
        )
        if orphan_targets:
            events.append({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "downloader": orphan_targets[0].get("downloader") or "",
                "brush_hash": "",
                "brush_title": "（孤儿回收：只有辅种，刷流伙伴已消失）",
                "cross": orphan_targets,
                "cross_uploaded": sum(int(item.get("uploaded") or 0) for item in orphan_targets),
                "dry_run": self._dry_run,
                "deleted": not self._dry_run,
            })
            if orphan_deleted:
                # 孤儿真正被删除的流量同样计入累计
                uploaded_total += sum(int(item.get("uploaded") or 0)
                                      for item in orphan_targets
                                      if item.get("hash") in orphan_deleted)

        # 裁剪事件日志
        if len(events) > _MAX_EVENTS:
            events = events[-_MAX_EVENTS:]

        self.save_data("watch_states", watch_states)
        self.save_data("link_map", link_map)
        self.save_data("events", events)
        self.save_data("cross_count", cross_seen_total)
        self.save_data("cross_present", cross_present)
        if cleaned_total > 0 or orphan_deleted:
            # 只有真正删除过辅种种子（联动或孤儿回收）才写入累计流量，试运行不计入
            self.save_data("uploaded_total", uploaded_total)

        summary = "\n".join(summary_lines + orphan_lines) if (summary_lines or orphan_lines) else "本轮无刷流种子被删除"
        if self._notify and (summary_lines or orphan_lines):
            self.post_message(
                mtype=None,
                title="【刷流辅种联动清理】",
                text=summary,
            )
        logger.info(f"刷流辅种联动清理：本轮删除刷流种子 {deleted_total} 个，"
                    f"{'记录' if self._dry_run else '清理'}辅种种子 {cleaned_total} 个，"
                    f"回收孤儿辅种种子 {len(orphan_targets)} 个，"
                    f"累计辅种刷出流量 {uploaded_total / _GB:.2f} GB")
        return summary

    def __clean_cross_seeds(
        self,
        seed: Dict[str, Any],
        link_map: Dict[str, Any],
        cross_snapshot: Dict[str, Dict[str, Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """找出并删除因某个刷流种子而被下载的辅种种子。"""
        targets: List[Dict[str, Any]] = []
        seen: Set[str] = set()

        def collect(downloader: str, info_hash: str) -> None:
            key = f"{downloader}:{info_hash}"
            if key in seen:
                return
            record = (cross_snapshot.get(downloader) or {}).get(info_hash)
            if record is None:
                return
            if not has_cross_tag(record.get("tags") or [], self._cross_keyword):
                return
            if self._protect_downloading and not record.get("complete", False):
                return
            seen.add(key)
            targets.append({
                "downloader": downloader,
                "hash": info_hash,
                "title": record.get("title") or "",
                "uploaded": int(record.get("uploaded") or 0),
            })

        # 来源一：插件积累的观察映射（刷流种子 hash -> 辅种种子 hash）
        entry = link_map.get(seed["hash"])
        if entry:
            for downloader, items in (entry.get("cross") or {}).items():
                for item in items:
                    info_hash = item.get("hash") if isinstance(item, dict) else item
                    collect(downloader, info_hash)

        # 来源二：标题匹配兜底（覆盖映射未建立前刷流种子就被删除的情况）
        for downloader, cross_now in cross_snapshot.items():
            for info_hash, record in cross_now.items():
                if f"{downloader}:{info_hash}" in seen:
                    continue
                if titles_match(seed.get("title") or "", record.get("title") or "", "normalized"):
                    collect(downloader, info_hash)

        deleted_hashes: List[str] = []
        if targets and not self._dry_run:
            deleted_hashes = self.__delete_cross_targets(targets)

        return {"targets": targets, "deleted_hashes": deleted_hashes}

    def __delete_cross_targets(self, targets: List[Dict[str, Any]]) -> List[str]:
        """按下载器分组删除辅种种子，返回成功删除的 hash 列表。"""
        by_downloader: Dict[str, List[str]] = {}
        for target in targets:
            by_downloader.setdefault(target["downloader"], []).append(target["hash"])
        deleted_hashes: List[str] = []
        helper = DownloaderHelper()
        for downloader, hashes in by_downloader.items():
            service = helper.get_service(name=downloader)
            instance = getattr(service, "instance", None) if service else None
            if instance is None:
                continue
            try:
                if instance.delete_torrents(ids=hashes, delete_file=self._delete_files):
                    deleted_hashes.extend(hashes)
                    logger.info(f"刷流辅种联动清理：删除辅种种子 {len(hashes)} 个")
            except Exception as err:  # noqa: BLE001
                logger.error(f"刷流辅种联动清理：删除下载器 {downloader} 辅种种子失败：{err}")
        return deleted_hashes

    def __reap_orphan_cross_seeds(
        self,
        link_map: Dict[str, Any],
        brush_snapshot: Dict[str, Dict[str, Dict[str, Any]]],
        cross_snapshot: Dict[str, Dict[str, Dict[str, Any]]],
        handled_hashes: Set[str] = set(),
    ) -> Tuple[List[str], List[Dict[str, Any]], List[str]]:
        """回收孤儿辅种种子：刷流伙伴已确认消失、只剩辅种种子的异常种子。

        成因：辅种种子晚到（刷流删种后 IYUU 才下载）、上轮清理异常失败、
        或下载未完成时被保护开关跳过。每轮扫描都会复查这类种子，
        晚到的孤儿在后续轮次被回收，不必等下一轮清理窗口。
        判定与联动清理一致：标签含辅种关键词 + 标题与已消失刷流种子匹配，双条件防误删。
        handled_hashes 排除本轮联动清理已处理的目标，避免同一批种子重复计数。
        返回 (摘要行, 已处理目标, 成功删除的 hash)；试运行只记录不删除，
        受保护未完成的只提示不删除。
        """
        live_hashes: Set[str] = set()
        for brush_now in brush_snapshot.values():
            live_hashes.update(brush_now.keys())
        dead_entries = [item for item in link_map.items() if item[0] not in live_hashes]

        lines: List[str] = []
        targets: List[Dict[str, Any]] = []
        for name, cross_now in cross_snapshot.items():
            for cross_hash, record in cross_now.items():
                if cross_hash in handled_hashes:
                    continue
                if not has_cross_tag(record.get("tags") or [], self._cross_keyword):
                    continue
                title = record.get("title") or ""
                partner = next((entry for brush_hash, entry in dead_entries
                                if titles_match(entry.get("title") or "", title, "normalized")), None)
                if partner is None:
                    continue
                uploaded = int(record.get("uploaded") or 0)
                target = {
                    "downloader": name,
                    "hash": cross_hash,
                    "title": title,
                    "uploaded": uploaded,
                }
                if self._protect_downloading and not record.get("complete", False):
                    lines.append(
                        f"[孤儿] {title}（{name}，未完成受保护暂不清理，"
                        f"{uploaded / _GB:.2f} GB）"
                    )
                    continue
                targets.append(target)
                state_text = "试运行记录" if self._dry_run else "已清理"
                lines.append(
                    f"[孤儿] {title}（{name}，{state_text}，{uploaded / _GB:.2f} GB）"
                )
        deleted_hashes: List[str] = []
        if targets and not self._dry_run:
            deleted_hashes = self.__delete_cross_targets(targets)
        return lines, targets, deleted_hashes

    def __site_names(self) -> List[str]:
        """读取 MoviePilot 站点名单，用于标签站点名精确匹配；失败时返回空列表。"""
        try:
            from app.db.oper.site import SiteOper

            sites = SiteOper().list_order_by_pri() or []
            return [str(getattr(site, "name", "") or "") for site in sites if getattr(site, "name", None)]
        except Exception:  # noqa: BLE001
            return []

    def __load_watch_states(self) -> Dict[str, Any]:
        """读取刷流种子差量快照。"""
        data = self.get_data("watch_states")
        return data if isinstance(data, dict) else {}

    def __watched_seed_count(self) -> int:
        """统计当前监控的刷流种子总数（跨所有下载器）。"""
        total = 0
        for hashes in self.__load_watch_states().values():
            total += len(hashes) if isinstance(hashes, dict) else 0
        return total

    def __load_link_map(self) -> Dict[str, Any]:
        """读取刷流种子到辅种种子的观察映射。"""
        data = self.get_data("link_map")
        return data if isinstance(data, dict) else {}

    def __load_cross_count(self) -> int:
        """读取最近一轮扫描观察到的辅种种子总数。"""
        data = self.get_data("cross_count")
        try:
            return int(data)
        except (TypeError, ValueError):
            return 0

    def __load_cross_present(self) -> Dict[str, Any]:
        """读取当前在场的刷流种子 ↔ 辅种种子配对（详情页展示用）。"""
        data = self.get_data("cross_present")
        return data if isinstance(data, dict) else {}

    def __load_uploaded_total(self) -> int:
        """读取累计辅种刷出流量（字节）。"""
        data = self.get_data("uploaded_total")
        try:
            return int(data)
        except (TypeError, ValueError):
            return 0

    def __load_events(self) -> List[Dict[str, Any]]:
        """读取清理事件日志。"""
        data = self.get_data("events")
        return data if isinstance(data, list) else []

    def __today_stats(self) -> Dict[str, int]:
        """统计今天删除的刷流种子数、清理的辅种种子数与刷出流量。"""
        today = time.strftime("%Y-%m-%d")
        deleted = 0
        cleaned = 0
        uploaded = 0
        for entry in self.__load_events():
            if str(entry.get("time") or "").startswith(today):
                deleted += 1
                cleaned += len(entry.get("cross") or [])
                uploaded += int(entry.get("cross_uploaded") or 0)
        return {"deleted": deleted, "cleaned": cleaned, "uploaded": uploaded}

    @staticmethod
    def __card(title: str, value: str, icon: str, cols: int, md: int) -> Dict[str, Any]:
        """构造一个统计卡片元素。"""
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [
                {
                    "component": "VCard",
                    "props": {"variant": "tonal"},
                    "content": [
                        {"component": "VCardTitle", "text": title},
                        {"component": "VCardText",
                         "content": [{"component": "VIcon", "props": {"icon": icon}}],
                         "props": {"class": "d-flex align-center justify-center pb-2"}},
                        {"component": "VCardText",
                         "props": {"class": "text-h5 text-center"},
                         "text": value},
                    ],
                }
            ],
        }

    @staticmethod
    def __bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        """把配置值限制为闭区间内的整数。"""
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, number))
