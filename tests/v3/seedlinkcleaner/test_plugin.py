"""刷流辅种联动清理插件的纯逻辑测试。

覆盖标题归一化与匹配、刷流/辅种标签判定、完成度判定、配置边界，
以及一轮扫描的差量检测与双条件清理流程（宿主依赖以桩模块注入）。
"""

import sys
import types
import time
from typing import Any, Dict, List, Optional


def _install_stub_modules():
    """注入插件导入的宿主模块桩，使纯逻辑可以在无宿主环境下运行。"""
    if "app" in sys.modules:
        return (sys.modules["app.sdk.services"].DownloaderHelper,
                sys.modules["app.sdk.scheduler"]._Scheduler)

    app = types.ModuleType("app")
    schemas = types.ModuleType("app.schemas")
    schemas_types = types.ModuleType("app.schemas.types")
    sdk = types.ModuleType("app.sdk")
    sdk_plugin = types.ModuleType("app.sdk.plugin")
    sdk_events = types.ModuleType("app.sdk.events")
    sdk_logging = types.ModuleType("app.sdk.logging")
    sdk_services = types.ModuleType("app.sdk.services")
    sdk_scheduler = types.ModuleType("app.sdk.scheduler")

    class _StubBase:
        """_PluginBase 桩：提供插件运行所需的数据与配置接口。"""

        _stub_data: Dict[str, Any] = {}

        def get_data(self, key: str, default: Any = None) -> Any:
            return self._stub_data.get(key, default)

        def save_data(self, key: str, value: Any) -> None:
            self._stub_data[key] = value

        def del_data(self, key: str) -> None:
            self._stub_data.pop(key, None)

        def update_config(self, config: Dict[str, Any]) -> bool:
            self._stub_config.update(config)
            return True

        _stub_config: Dict[str, Any] = {}

        def post_message(self, **kwargs: Any) -> None:
            self._stub_messages.append(kwargs)

        _stub_messages: List[Dict[str, Any]] = []

    class _Response:
        def __init__(self, success: bool = True, message: str = "", data: Any = None):
            self.success = success
            self.message = message
            self.data = data

    class _EventType:
        PluginAction = "PluginAction"

    class _Scheduler:
        """宿主调度器桩：记录一次性任务提交与取消。"""

        submitted: List[Dict[str, Any]] = []
        removed: List[Tuple[str, str]] = []

        @staticmethod
        def add_plugin_once_job(plugin_id, job_id, func, name, delay_seconds=0):
            _Scheduler.submitted.append({
                "plugin_id": plugin_id, "job_id": job_id, "func": func,
                "name": name, "delay_seconds": delay_seconds,
            })
            return True

        @staticmethod
        def remove_plugin_once_job(plugin_id, job_id):
            _Scheduler.removed.append((plugin_id, job_id))
            return True

    sdk_scheduler.add_plugin_once_job = _Scheduler.add_plugin_once_job
    sdk_scheduler.remove_plugin_once_job = _Scheduler.remove_plugin_once_job
    sdk_scheduler._Scheduler = _Scheduler

    class _BaseModel:
        """pydantic BaseModel 桩：接受 kwargs 并直接挂成属性。"""

        def __init__(self, **kwargs: Any):
            for key, value in kwargs.items():
                setattr(self, key, value)

    pydantic_stub = types.ModuleType("pydantic")
    pydantic_stub.BaseModel = _BaseModel

    class _DownloaderHelper:
        """下载器助手桩：类级注册表供插件每次新建实例时读取。"""

        _registry: Dict[str, Any] = {}
        deleted_calls: List[Dict[str, Any]] = []

        def __init__(self, services: Optional[Dict[str, Any]] = None):
            self._services = services if services is not None else dict(self._registry)
            self.deleted_calls = []

        def get_services(self, name_filters=None):
            if not self._services:
                return {}
            if name_filters:
                return {n: s for n, s in self._services.items() if n in name_filters}
            return dict(self._services)

        def get_service(self, name: str):
            return self._services.get(name)

    sdk_plugin._PluginBase = _StubBase
    sdk_events.Event = object

    def _register(*args, **kwargs):
        """eventmanager.register 装饰器桩：原样返回函数。"""
        def decorator(func):
            return func
        return decorator

    sdk_events.eventmanager = types.SimpleNamespace(register=_register)
    sdk_logging.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    schemas.Response = _Response
    schemas_types.EventType = _EventType
    sdk_services.DownloaderHelper = _DownloaderHelper

    app.schemas = schemas
    app.sdk = sdk
    sys.modules.update({
        "app": app,
        "app.schemas": schemas,
        "app.schemas.types": schemas_types,
        "app.sdk": sdk,
        "app.sdk.plugin": sdk_plugin,
        "app.sdk.events": sdk_events,
        "app.sdk.logging": sdk_logging,
        "app.sdk.services": sdk_services,
        "app.sdk.scheduler": sdk_scheduler,
        "pydantic": pydantic_stub,
    })
    return _DownloaderHelper, _Scheduler


_DownloaderHelper, _Scheduler = _install_stub_modules()

import os  # noqa: E402
_WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_PLUGIN_FILE = os.path.join(_WORKSPACE_ROOT, "plugins.v3", "seedlinkcleaner", "__init__.py")

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("seedlinkcleaner", _PLUGIN_FILE)
_seedlinkcleaner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_seedlinkcleaner)

NAME_MODES = _seedlinkcleaner.NAME_MODES
SeedLinkCleaner = _seedlinkcleaner.SeedLinkCleaner
has_brush_tag = _seedlinkcleaner.has_brush_tag
has_cross_tag = _seedlinkcleaner.has_cross_tag
is_complete = _seedlinkcleaner.is_complete
normalize_title = _seedlinkcleaner.normalize_title
torrent_hash = _seedlinkcleaner.torrent_hash
torrent_progress = _seedlinkcleaner.torrent_progress
torrent_tags = _seedlinkcleaner.torrent_tags
torrent_title = _seedlinkcleaner.torrent_title
titles_match = _seedlinkcleaner.titles_match
torrent_uploaded = _seedlinkcleaner.torrent_uploaded
extract_site = _seedlinkcleaner.extract_site
extract_site_from_tags = _seedlinkcleaner.extract_site_from_tags


class _FakeTorrent:
    """qBittorrent 风格的种子桩：字段同时支持属性与 dict 访问。"""

    def __init__(self, hash: str, name: str, tags: str, state: str = "uploading", progress: float = 1.0,
                 uploaded: Any = None):
        self.hash = hash
        self.name = name
        self.tags = tags
        self.state = state
        self.progress = progress
        self.uploaded = uploaded

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


class _FakeService:
    """下载器服务桩。"""

    def __init__(self, name: str, torrents: List[Any]):
        self.name = name
        self.type = "qbittorrent"
        self.instance = _FakeDownloader(torrents)


class _FakeDownloader:
    """下载器实例桩：记录删除调用。"""

    def __init__(self, torrents: List[Any]):
        self._torrents = torrents
        self.deleted_calls: List[Dict[str, Any]] = []

    def is_inactive(self) -> bool:
        return False

    def get_torrents(self, ids=None):
        if ids:
            return [t for t in self._torrents if t.hash in ids], None
        return list(self._torrents), None

    def delete_torrents(self, ids, delete_file=True):
        self.deleted_calls.append({"ids": list(ids), "delete_file": delete_file})
        self._torrents = [t for t in self._torrents if t.hash not in ids]
        return True


def _make_plugin(downloader: str, torrents: List[_FakeTorrent], **config) -> SeedLinkCleaner:
    """构造配置好并注入下载器服务的插件实例。"""
    plugin = SeedLinkCleaner()
    plugin._stub_data = {}
    plugin._stub_messages = []
    plugin._stub_config = {}
    plugin.init_plugin({
        "enabled": True,
        "dry_run": config.pop("dry_run", True),
        "downloaders": [downloader] if downloader else [],
        "brush_keyword": config.pop("brush_keyword", "刷流"),
        "cross_keyword": config.pop("cross_keyword", "辅种"),
        **config,
    })
    service = _FakeService(downloader, torrents)
    _DownloaderHelper._registry = {downloader: service}
    return plugin


def _set_torrents(plugin: SeedLinkCleaner, torrents: List[_FakeTorrent]) -> None:
    """替换下载器中的种子列表。"""
    _service(plugin).instance._torrents = torrents


def _service(plugin: SeedLinkCleaner) -> _FakeService:
    """取回注入的下载器服务桩。"""
    return list(_DownloaderHelper._registry.values())[0]


def test_normalize_title_strips_brackets_and_lowercases() -> None:
    """归一化标题应去除站点括注并忽略大小写与分隔符差异。"""
    assert normalize_title("Movie【M-Team】2024 REPACK") == "movie2024repack"
    assert normalize_title("[HDS]Wonder.Woman.2024.1080p") == "wonderwoman20241080p"


def test_titles_match_modes() -> None:
    """三种匹配模式的行为符合预期。"""
    a = "Movie【M-Team】2024"
    b = "[HDS]Movie 2024"
    assert titles_match(a, b, "exact") is False
    assert titles_match(a, b, "normalized") is True
    assert titles_match("Movie 2024", "Movie 2024 REPACK", "loose") is True
    assert titles_match("", b, "loose") is False


def test_brush_keyword_matching() -> None:
    """刷流关键词按子串匹配：标签包含关键词即命中。"""
    assert has_brush_tag(["刷流"], "刷流") is True
    assert has_brush_tag(["刷流-聆音"], "刷流") is True
    assert has_brush_tag(["辅种"], "刷流") is False
    assert has_brush_tag(["我的刷流任务"], "刷流") is True


def test_cross_keyword_matching() -> None:
    """辅种关键词按子串匹配：「已整理」不含「辅种」，订阅种子不会被误识别。"""
    assert has_cross_tag(["已整理", "辅种"], "辅种") is True
    assert has_cross_tag(["已整理"], "辅种") is False
    assert has_cross_tag(["不辅种"], "辅种") is True


def test_complete_detection() -> None:
    """完成度按 progress 判定，兼容 0~1 与 0~100 两种口径。"""
    assert is_complete(_FakeTorrent("a", "t", "", progress=1.0), "qbittorrent") is True
    assert is_complete(_FakeTorrent("a", "t", "", progress=100), "qbittorrent") is True
    assert is_complete(_FakeTorrent("a", "t", "", progress=50.0), "qbittorrent") is False


def test_bounded_int_clamps() -> None:
    """配置数值应被限制在合法区间。"""
    assert SeedLinkCleaner._SeedLinkCleaner__bounded_int("0", 5, 1, 1440) == 1
    assert SeedLinkCleaner._SeedLinkCleaner__bounded_int("9999", 5, 1, 1440) == 1440
    assert SeedLinkCleaner._SeedLinkCleaner__bounded_int(None, 5, 1, 1440) == 5
    assert SeedLinkCleaner._SeedLinkCleaner__bounded_int("abc", 5, 1, 1440) == 5


def test_scan_detects_deleted_brush_seed_and_cleans_cross() -> None:
    """一轮扫描：基线建立后刷流种子消失，应命中并清理关联辅种种子。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音", progress=1.0)
    cross = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", progress=1.0)
    plugin = _make_plugin("qbit", [brush, cross], dry_run=False)
    first = plugin.scan()
    assert first == "本轮无刷流种子被删除"
    assert "qbit" in plugin._stub_data["watch_states"]

    # 刷流种子被刷流插件删除，只剩辅种种子
    _set_torrents(plugin, [cross])
    summary = plugin.scan()
    assert "已删除，命中辅种种子 1 个" in summary
    assert _service(plugin).instance.deleted_calls[-1]["ids"] == ["cross1"]
    assert _service(plugin).instance.deleted_calls[-1]["delete_file"] is True
    events = plugin._stub_data["events"]
    assert events[-1]["cross"][0]["hash"] == "cross1"


def test_scan_dry_run_records_without_deleting() -> None:
    """试运行模式下只记录不删除。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    cross = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", progress=1.0)
    plugin = _make_plugin("qbit", [brush, cross], dry_run=True)
    plugin.scan()
    _set_torrents(plugin, [cross])
    summary = plugin.scan()
    assert "试运行记录" in summary
    assert _service(plugin).instance.deleted_calls == []


def test_scan_requires_cross_tag_to_delete() -> None:
    """不带辅种标签的同标题种子不得被删除。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    plain = _FakeTorrent("plain1", "Movie 2024", "已整理", progress=1.0)
    plugin = _make_plugin("qbit", [brush, plain], dry_run=False)
    plugin.scan()
    _set_torrents(plugin, [])
    summary = plugin.scan()
    assert "未发现关联辅种种子" in summary
    assert _service(plugin).instance.deleted_calls == []


def test_scan_protects_downloading_cross_seed() -> None:
    """未下载完成的辅种种子在保护开关开启时不得被删除。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    downloading = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", progress=0.4)
    plugin = _make_plugin("qbit", [brush, downloading], dry_run=False)
    plugin.scan()
    _set_torrents(plugin, [])
    summary = plugin.scan()
    assert "未发现关联辅种种子" in summary
    assert _service(plugin).instance.deleted_calls == []


def test_scan_title_matching_fallback_without_link_map() -> None:
    """观察映射为空时（刷流种子在基线前就被删），标题匹配兜底仍应命中。"""
    plugin = _make_plugin("qbit", [], dry_run=False)
    plugin._stub_data["watch_states"] = {"qbit": {}}
    plugin._stub_data["events"] = []
    plugin._stub_data["link_map"] = {}
    brush_gone = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    plugin._stub_data["watch_states"] = {
        "qbit": {"brush1": {"title": "Movie【M-Team】2024", "last_seen": time.time()}},
    }
    _set_torrents(plugin, [
        _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", progress=1.0),
    ])
    summary = plugin.scan()
    assert "命中辅种种子 1 个" in summary
    assert "已删除 1 个" in summary


def test_scan_keeps_mapping_for_live_brush_seed() -> None:
    """刷流种子仍在下载器时，观察映射应按标题积累。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    cross = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种")
    plugin = _make_plugin("qbit", [brush, cross], dry_run=True)
    plugin.scan()
    link_map = plugin._stub_data["link_map"]
    assert "brush1" in link_map
    cross_item = link_map["brush1"]["cross"]["qbit"][0]
    assert cross_item["hash"] == "cross1"
    assert cross_item["title"] == "Movie 2024"
    assert plugin._stub_data["cross_count"] == 1


def test_scan_warns_when_brush_tag_mismatch_on_baseline() -> None:
    """基线建立时若无刷流种子但存在带标签种子，应输出配置自检提示。"""
    import sys

    log = sys.modules["app.sdk.logging"].logger
    warnings: List[str] = []
    log.warning = warnings.append

    brush = _FakeTorrent("plain1", "Movie 2024", "MyBrush")
    plugin = _make_plugin("qbit", [brush], dry_run=True)
    plugin.scan()
    assert any("自定义关键词" in text and "MyBrush" in text for text in warnings)


def test_onlyonce_schedules_run_and_resets_toggle() -> None:
    """勾选立即运行一次保存后：提交一次性任务且配置里的开关复位为关。"""
    _Scheduler.submitted.clear()
    _Scheduler.removed.clear()
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    plugin = SeedLinkCleaner()
    plugin._stub_data = {}
    plugin._stub_messages = []
    plugin._stub_config = {}
    plugin.init_plugin({"enabled": True, "onlyonce": True})
    assert len(_Scheduler.submitted) == 1
    assert _Scheduler.submitted[0]["job_id"] == "SeedLinkCleaner.OnceRun"
    assert _Scheduler.submitted[0]["func"] == plugin.scan
    assert plugin._stub_config.get("onlyonce") is False


def test_reset_clears_runtime_data_and_resets_toggle() -> None:
    """勾选数据重置保存后：清空全部种子记录且配置里的开关复位为关。"""
    plugin = SeedLinkCleaner()
    plugin._stub_data = {"watch_states": {"qbit": {}}, "link_map": {"x": {}},
                         "events": [{"a": 1}], "cross_count": 5}
    plugin._stub_config = {}
    plugin.init_plugin({"enabled": True, "reset": True})
    assert "watch_states" not in plugin._stub_data
    assert "link_map" not in plugin._stub_data
    assert "events" not in plugin._stub_data
    assert "cross_count" not in plugin._stub_data
    assert plugin._stub_config.get("reset") is False


def test_onlyonce_and_reset_together_clear_first_then_scan() -> None:
    """两个开关同时开启：先清空数据，再安排延迟扫描（扫描一定发生在清空之后）。"""
    _Scheduler.submitted.clear()
    _Scheduler.removed.clear()
    plugin = SeedLinkCleaner()
    plugin._stub_data = {"watch_states": {"qbit": {}}, "link_map": {"x": {}},
                         "events": [{"a": 1}], "cross_count": 5}
    plugin._stub_config = {}
    plugin.init_plugin({"enabled": True, "onlyonce": True, "reset": True})
    assert "watch_states" not in plugin._stub_data
    assert "link_map" not in plugin._stub_data
    assert len(_Scheduler.submitted) == 1
    assert _Scheduler.submitted[0]["func"] == plugin.scan
    assert plugin._stub_config.get("onlyonce") is False
    assert plugin._stub_config.get("reset") is False


def test_watched_seed_count_sums_across_downloaders() -> None:
    """「监控刷流种子」卡片应统计跨下载器的种子总数，而不是下载器数量。"""
    plugin = SeedLinkCleaner()
    plugin._stub_data = {"watch_states": {"qbit": {"a": {}, "b": {}, "c": {}}, "tr": {"d": {}}}}
    count = plugin._SeedLinkCleaner__watched_seed_count()
    assert count == 4


def test_extract_site_from_title_markers() -> None:
    """从标题开头的站点标记提取站点名。"""
    assert extract_site("Movie【M-Team】2024") == "M-Team"
    assert extract_site("[HDS]Movie 2024") == "HDS"
    assert extract_site("（某站）Movie") == "某站"
    assert extract_site("(site) Movie") == "site"
    assert extract_site("Movie 2024") == ""


def test_extract_site_from_tags_prefers_site_list_then_brush_suffix() -> None:
    """标签站点提取：站点名单精确匹配优先，其次取刷流标签后缀。"""
    assert extract_site_from_tags(["已整理", "辅种", "聆音"], ["聆音", "M-Team"]) == "聆音"
    assert extract_site_from_tags(["刷流-聆音"], ["M-Team"]) == "聆音"
    assert extract_site_from_tags(["刷流-聆音"], [], "刷流") == "聆音"
    assert extract_site_from_tags(["已整理", "辅种"], ["聆音"]) == ""
    assert extract_site_from_tags(["自定义刷流-X"], [], "刷流") == ""


def test_page_lists_monitored_seeds_with_cross_children() -> None:
    """详情页种子列表：刷流种子行 + 当前在场辅种种子子行（缩进样式），全量显示。"""
    plugin = SeedLinkCleaner()
    plugin._stub_data = {
        "watch_states": {"qbit": {
            "h1": {"title": "Movie【M-Team】2024", "tags": ["刷流-聆音"], "state": "uploading"},
        }},
        "cross_present": {"h1": [
            {"hash": "c1", "title": "Movie 2024", "tags": ["辅种", "聆音"]},
        ]},
    }
    plugin._enabled = True
    page = plugin.get_page()

    def _collect(items):
        for item in items:
            if not isinstance(item, dict):
                continue
            if "text" in item:
                yield str(item["text"])
            for key in ("content", "props"):
                if key in item and isinstance(item[key], list):
                    yield from _collect(item[key])

    texts = list(_collect(page))
    assert any("监控中的种子" in text for text in texts)
    assert any("Movie【M-Team】2024" in text for text in texts)
    assert any("Movie 2024" in text for text in texts)

    def _find_indent(items):
        for item in items:
            if not isinstance(item, dict):
                continue
            props = item.get("props")
            if isinstance(props, dict) and "ml-6" in str(props.get("class", "")):
                return True
            for key in ("content",):
                if isinstance(item.get(key), list) and _find_indent(item[key]):
                    return True
        return False

    assert _find_indent(page)

    def _has_warning_color(items):
        for item in items:
            if not isinstance(item, dict):
                continue
            props = item.get("props")
            if isinstance(props, dict) and "text-warning" in str(props.get("class", "")):
                return True
            for key in ("content",):
                if isinstance(item.get(key), list) and _has_warning_color(item[key]):
                    return True
        return False

    assert _has_warning_color(page)


def test_uploaded_reading_handles_shapes_and_missing() -> None:
    """上传量读取：qBittorrent dict 字段、Tr 属性字段、缺失与负值按 0 计。"""
    qbit = _FakeTorrent("a", "t", "", uploaded=1073741824)
    assert torrent_uploaded(qbit, "qbittorrent") == 1073741824
    tr = _FakeTorrent("a", "t", "")
    tr.uploaded = 536870912
    assert torrent_uploaded(tr, "transmission") == 536870912
    missing = _FakeTorrent("a", "t", "")
    assert torrent_uploaded(missing, "qbittorrent") == 0
    negative = _FakeTorrent("a", "t", "", uploaded=-5)
    assert torrent_uploaded(negative, "qbittorrent") == 0


def test_scan_records_cross_uploaded_and_accumulates_total() -> None:
    """正式删除时：事件记录单条流量，累计总量跨事件累加并持久化。"""
    gb = 1024 ** 3
    brush1 = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    cross1 = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", uploaded=3 * gb)
    plugin = _make_plugin("qbit", [brush1, cross1], dry_run=False)
    plugin.scan()
    assert "uploaded_total" not in plugin._stub_data

    # 刷流种子一被删，辅种种子被清理，累计 3 GB
    _set_torrents(plugin, [cross1])
    summary = plugin.scan()
    assert "刷出流量 3.00 GB" in summary
    events = plugin._stub_data["events"]
    assert events[-1]["cross"][0]["uploaded"] == 3 * gb
    assert events[-1]["cross_uploaded"] == 3 * gb
    assert plugin._stub_data["uploaded_total"] == 3 * gb

    # 再来一轮，累计到 4 GB
    brush2 = _FakeTorrent("brush2", "Show【HDS】2025", "刷流-HDS")
    cross2 = _FakeTorrent("cross2", "Show 2025", "已整理,辅种", uploaded=1 * gb)
    _set_torrents(plugin, [brush2, cross2])
    plugin.scan()
    _set_torrents(plugin, [cross2])
    plugin.scan()
    assert plugin._stub_data["uploaded_total"] == 4 * gb
    assert plugin._stub_data["events"][-1]["cross_uploaded"] == 1 * gb


def test_dry_run_records_uploaded_without_accumulating() -> None:
    """试运行：事件记录流量，但不计入累计总量。"""
    gb = 1024 ** 3
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    cross = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", uploaded=2 * gb)
    plugin = _make_plugin("qbit", [brush, cross], dry_run=True)
    plugin.scan()
    _set_torrents(plugin, [cross])
    summary = plugin.scan()
    assert "试运行记录" in summary
    events = plugin._stub_data["events"]
    assert events[-1]["cross_uploaded"] == 2 * gb
    assert plugin._stub_data.get("uploaded_total", 0) == 0
    assert _service(plugin).instance.deleted_calls == []


def test_reset_clears_uploaded_total() -> None:
    """数据重置应一并清空累计流量。"""
    plugin = SeedLinkCleaner()
    plugin._stub_data = {"uploaded_total": 12345, "events": [{"a": 1}]}
    plugin._stub_config = {}
    plugin.init_plugin({"enabled": True, "reset": True})
    assert "uploaded_total" not in plugin._stub_data


def test_page_shows_cumulative_uploaded_card() -> None:
    """详情页应展示「辅种累计刷出流量」卡片与事件流量列。"""
    gb = 1024 ** 3
    plugin = SeedLinkCleaner()
    plugin._stub_data = {
        "events": [{
            "time": "2026-12-19 10:00:00", "downloader": "qbit",
            "brush_title": "Movie【M-Team】2024", "cross": [],
            "cross_uploaded": 5 * gb, "dry_run": False, "deleted": True,
        }],
        "uploaded_total": 5 * gb,
    }
    plugin._enabled = True
    page = plugin.get_page()

    def _collect(items):
        for item in items:
            if not isinstance(item, dict):
                continue
            if "text" in item:
                yield str(item["text"])
            for key in ("content",):
                if isinstance(item.get(key), list):
                    yield from _collect(item[key])

    texts = list(_collect(page))
    assert any("辅种累计刷出流量" in text for text in texts)
    assert any("5.00 GB" in text for text in texts)
    assert any("刷出流量" in text for text in texts)


def test_orphan_cross_seed_reaped_when_arrives_after_brush_deleted() -> None:
    """孤儿回收：辅种种子在刷流种子删后才晚到，下一轮扫描应回收并计入累计流量。"""
    gb = 1024 ** 3
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    cross = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", uploaded=2 * gb)
    plugin = _make_plugin("qbit", [brush, cross], dry_run=False)
    plugin.scan()
    # 刷流种子与辅种种子同时消失（联动清理窗口内没有辅种）
    _set_torrents(plugin, [])
    plugin.scan()
    assert plugin._stub_data["events"][-1]["cross"] == []
    # 辅种种子晚到：只剩孤儿
    _set_torrents(plugin, [cross])
    summary = plugin.scan()
    assert "[孤儿]" in summary
    assert "已清理" in summary
    assert _service(plugin).instance.deleted_calls[-1]["ids"] == ["cross1"]
    events = plugin._stub_data["events"]
    assert "（孤儿回收：只有辅种，刷流伙伴已消失）" in events[-1]["brush_title"]
    assert events[-1]["cross_uploaded"] == 2 * gb
    assert plugin._stub_data["uploaded_total"] == 2 * gb


def test_orphan_cross_seed_protected_when_incomplete_then_reaped() -> None:
    """孤儿回收：未完成的孤儿受保护只提示，完成后下一轮回收。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    downloading = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", progress=0.4)
    plugin = _make_plugin("qbit", [brush, downloading], dry_run=False)
    plugin.scan()
    # 刷流消失，孤儿还在下载中：受保护只提示不删除
    _set_torrents(plugin, [downloading])
    summary = plugin.scan()
    assert "[孤儿]" in summary
    assert "受保护暂不清理" in summary
    assert _service(plugin).instance.deleted_calls == []
    # 下载完成后：下一轮回收
    complete = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种", progress=1.0)
    _set_torrents(plugin, [complete])
    summary = plugin.scan()
    assert "[孤儿]" in summary
    assert "已清理" in summary
    assert _service(plugin).instance.deleted_calls[-1]["ids"] == ["cross1"]


def test_orphan_cross_seed_dry_run_records_without_deleting() -> None:
    """试运行：孤儿只记录不删除。"""
    brush = _FakeTorrent("brush1", "Movie【M-Team】2024", "刷流-聆音")
    cross = _FakeTorrent("cross1", "Movie 2024", "已整理,辅种")
    plugin = _make_plugin("qbit", [brush, cross], dry_run=True)
    plugin.scan()
    _set_torrents(plugin, [cross])
    summary = plugin.scan()
    assert "[孤儿]" in summary
    assert "试运行记录" in summary
    assert _service(plugin).instance.deleted_calls == []
    assert plugin._stub_data.get("uploaded_total", 0) == 0


def test_command_name_is_telegram_valid_and_action_kept() -> None:
    """远程命令名必须符合 Telegram BotCommand 规范（小写字母/数字/下划线），中文描述与 action 不变。"""
    import re

    commands = SeedLinkCleaner.get_command()
    assert len(commands) == 1
    item = commands[0]
    raw = item["cmd"]
    assert raw.startswith("/")
    assert re.fullmatch(r"[a-z][a-z0-9_]{0,31}", raw[1:]), raw
    assert item["desc"] and len(item["desc"]) <= 256
    assert item["data"]["action"] == "seedlinkcleaner_run"


def main() -> int:
    """以普通脚本方式运行全部测试。"""
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    for name, func in tests:
        try:
            func()
            print(f"PASS {name}")
        except AssertionError as err:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {err}")
        except Exception as err:  # noqa: BLE001
            failed += 1
            print(f"ERROR {name}: {type(err).__name__}: {err}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
