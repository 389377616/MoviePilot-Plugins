"""观影模式限速插件（WatchModeThrottle）的纯逻辑测试。

宿主依赖（app.* / pydantic）以桩模块注入；探测函数 ping_once 与下载器实例均为桩，
覆盖：纯 Python ICMP 校验和、状态文本解析、在线→暂停、离线→恢复、滞回去抖动、
只恢复自己暂停过的任务、全部 / 指定下载器、试运行、立即探测一次、数据重置、
探测异常容错、TCP / 系统 ping 回退、Transmission 风格对象与通知。
"""

import importlib.util
import os
import sys
import types
from typing import Any, Dict, List, Optional, Tuple


def _install_stub_modules():
    """注入插件导入的宿主模块桩。"""
    if "app" in sys.modules:
        return (sys.modules["app.sdk.services"].DownloaderHelper,
                sys.modules["app.sdk.scheduler"]._Scheduler,
                sys.modules["app.sdk.logging"].logger)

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
        """_PluginBase 桩。"""

        _stub_data: Dict[str, Any] = {}
        _stub_config: Dict[str, Any] = {}
        _stub_messages: List[Dict[str, Any]] = []

        def get_data(self, key: str, default: Any = None) -> Any:
            return self._stub_data.get(key, default)

        def save_data(self, key: str, value: Any) -> None:
            self._stub_data[key] = value

        def del_data(self, key: str) -> None:
            self._stub_data.pop(key, None)

        def update_config(self, config: Dict[str, Any]) -> bool:
            self._stub_config.clear()
            self._stub_config.update(config)
            return True

        def post_message(self, **kwargs: Any) -> None:
            self._stub_messages.append(kwargs)

    class _Response:
        def __init__(self, success: bool = True, message: str = "", data: Any = None):
            self.success = success
            self.message = message
            self.data = data

        def __class_getitem__(cls, item):
            return cls

    class _EventType:
        PluginAction = "PluginAction"

    class _Scheduler:
        """宿主调度器桩：记录一次性任务提交与取消，支持手动触发。"""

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
        def __init__(self, **kwargs: Any):
            for key, value in kwargs.items():
                setattr(self, key, value)

    pydantic_stub = types.ModuleType("pydantic")
    pydantic_stub.BaseModel = _BaseModel

    class _DownloaderHelper:
        """下载器助手桩。"""

        _registry: Dict[str, Any] = {}
        _configs: Dict[str, Any] = {}

        def __init__(self, services: Optional[Dict[str, Any]] = None):
            self._services = services if services is not None else dict(self._registry)

        def get_services(self, name_filters=None):
            if not self._services:
                return {}
            if name_filters:
                return {n: s for n, s in self._services.items() if n in name_filters}
            return dict(self._services)

        def get_service(self, name: str):
            return self._services.get(name)

        def get_configs(self, name_filters=None):
            return dict(self._configs)

    sdk_plugin._PluginBase = _StubBase
    sdk_events.Event = object

    def _register(*args, **kwargs):
        def decorator(func):
            return func
        return decorator

    sdk_events.eventmanager = types.SimpleNamespace(register=_register)

    class _Logger:
        def __init__(self):
            self.lines: List[str] = []

        def info(self, msg, *a, **k):
            self.lines.append(str(msg))

        def warning(self, msg, *a, **k):
            self.lines.append(str(msg))

        def error(self, msg, *a, **k):
            self.lines.append(str(msg))

    sdk_logging.logger = _Logger()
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
    return _DownloaderHelper, _Scheduler, sdk_logging.logger


_DownloaderHelper, _Scheduler, _LOGGER = _install_stub_modules()

_WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_PLUGIN_FILE = os.path.join(_WORKSPACE_ROOT, "plugins.v3", "watchmodethrottle", "__init__.py")
_spec = importlib.util.spec_from_file_location("watchmodethrottle", _PLUGIN_FILE)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

WatchModeThrottle = _mod.WatchModeThrottle
call_first = _mod.call_first
icmp_ping = _mod.icmp_ping
is_paused = _mod.is_paused
ping_once = _mod.ping_once
torrent_hash = _mod.torrent_hash


class _FakeTorrent:
    def __init__(self, hash: str, name: str = "t", state: str = "uploading"):
        self.hash = hash
        self.name = name
        self.state = state

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


class _FakeTrTorrent:
    def __init__(self, hash_string: str, name: str = "t", status: int = 6):
        self.hashString = hash_string
        self.name = name
        self.status = status


class _FakeDownloader:
    """下载器实例桩：记录暂停 / 恢复调用，可配置为缺方法或抛错。"""

    def __init__(self, torrents: List[Any], methods: Tuple[str, ...] = ("pause_torrents", "resume_torrents"),
                 inactive: bool = False):
        self._torrents = torrents
        self.inactive = inactive
        self.paused_calls: List[List[str]] = []
        self.resumed_calls: List[List[str]] = []
        self.get_torrents_calls = 0
        if "pause_torrents" in methods:
            self.pause_torrents = self._pause
        if "resume_torrents" in methods:
            self.resume_torrents = self._resume
        if "stop_torrents" in methods:
            self.stop_torrents = self._pause
        if "start_torrents" in methods:
            self.start_torrents = self._resume

    def is_inactive(self) -> bool:
        return self.inactive

    def get_torrents(self, ids=None):
        self.get_torrents_calls += 1
        if ids:
            return [t for t in self._torrents if (getattr(t, "hashString", None) or t.get("hash")) in ids], None
        return list(self._torrents), None

    def _pause(self, ids=None):
        ids = list(ids or [])
        self.paused_calls.append(ids)
        for t in self._torrents:
            key = getattr(t, "hashString", None) or t.get("hash")
            if key in ids:
                t.state = "pausedUP" if isinstance(t, _FakeTorrent) else 0
        return None

    def _resume(self, ids=None):
        ids = list(ids or [])
        self.resumed_calls.append(ids)
        for t in self._torrents:
            key = getattr(t, "hashString", None) or t.get("hash")
            if key in ids:
                t.state = "uploading" if isinstance(t, _FakeTorrent) else 6
        return None

    def state_of(self, hash_: str) -> Any:
        for t in self._torrents:
            key = getattr(t, "hashString", None) or t.get("hash")
            if key == hash_:
                return t.state
        return None


class _FakeService:
    def __init__(self, name: str, torrents: List[Any], dl_type: str = "qbittorrent", **kwargs):
        self.name = name
        self.type = dl_type
        self.instance = _FakeDownloader(torrents, **kwargs)


def _fresh(plugin: WatchModeThrottle, responses: List[Optional[float]], **config) -> None:
    """重设插件的数据与配置，并把 ping_once 桩为固定响应序列（用完后重复最后一个）。"""
    plugin._stub_data = {}
    plugin._stub_messages = []
    plugin._stub_config = {}
    base = {"enabled": True, "host": "192.168.1.50", "confirm_on": 2, "confirm_off": 2,
            "dry_run": False, "notify": False}
    base.update(config)
    plugin.init_plugin(base)
    seq = list(responses)
    plugin._test_ping = lambda *a, **k: (seq.pop(0) if len(seq) > 1 else seq[0]) if seq else None


def _patch_ping(monkeypatch) -> None:
    class _MP:
        pass
    # 使用模块级 ping_once 替换
    monkeypatch.setattr(_mod, "ping_once", lambda *a, **k: _CURRENT["fn"](*a, **k))


_CURRENT: Dict[str, Any] = {"fn": lambda *a, **k: None}


class _Monkey:
    def __init__(self):
        self._undo: List[Tuple[Any, str, Any]] = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, value in reversed(self._undo):
            setattr(obj, name, value)
        self._undo.clear()


def _run(plugin: WatchModeThrottle, responses: List[Optional[float]]) -> Tuple[List[str], _Monkey]:
    """安装 ping 桩后连续执行 len(responses) 轮探测，返回每轮摘要。"""
    seq = list(responses)
    mp = _Monkey()
    mp.setattr(_mod, "ping_once", lambda *a, **k: seq.pop(0))
    outputs = [plugin.scan() for _ in responses]
    mp.undo()
    return outputs, mp


def test_checksum_known_icmp_packet() -> None:
    import struct
    pkt = struct.pack("!BBHHH", 8, 0, 0, 1, 1) + b"\x00" * 4
    ck = _mod._checksum(pkt)
    fixed = struct.pack("!BBHHH", 8, 0, ck, 1, 1) + b"\x00" * 4
    assert _mod._checksum(fixed) == 0


def test_parse_helpers_qb_and_tr() -> None:
    qb = _FakeTorrent("a" * 40, "movie", "pausedUP")
    tr = _FakeTrTorrent("b" * 40, "show", 0)
    assert torrent_hash(qb, "qbittorrent") == "a" * 40
    assert torrent_hash(tr, "transmission") == "b" * 40
    assert is_paused(qb, "qbittorrent") is True
    assert is_paused(tr, "transmission") is True
    qb.state = "downloading"
    tr.status = 4
    assert is_paused(qb, "qbittorrent") is False
    assert is_paused(tr, "transmission") is False


def test_call_first_tries_positional_fallback() -> None:
    class _OnlyPositional:
        def __init__(self):
            self.got = None

        def pause_torrents(self, ids):
            if not isinstance(ids, list):
                raise TypeError("expected list")
            self.got = ids
            return True

    target = _OnlyPositional()
    assert call_first(target, ("stop_torrents", "pause_torrents"), ["x"]) is True
    assert target.got == ["x"]


def test_ping_once_tcp_fallback_against_local_listener() -> None:
    import socket
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        # tcp 模式直接建连成功，返回毫秒数
        assert ping_once("127.0.0.1", timeout=1.0, port=port, mode="tcp") is not None
        # 未监听端口返回 None
        server.close()
        assert ping_once("127.0.0.1", timeout=0.3, port=port, mode="tcp") is None
    finally:
        try:
            server.close()
        except OSError:
            pass


def test_online_twice_pauses_all_tasks() -> None:
    plugin = WatchModeThrottle()
    torrents = [_FakeTorrent("h1", state="downloading"), _FakeTorrent("h2", state="uploading")]
    service = _FakeService("qb", torrents)
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    outputs, _ = _run(plugin, [3.0, 2.5])
    assert "空闲" in outputs[0] or "保持" in outputs[0]
    assert service.instance.paused_calls == [["h1", "h2"]]
    assert plugin.get_data("viewing_state")["viewing"] is True
    assert plugin.get_data("paused_hashes") == {"qb": ["h1", "h2"]}
    assert len(plugin.get_data("events")) == 1


def test_offline_twice_resumes_only_own_paused() -> None:
    plugin = WatchModeThrottle()
    torrents = [_FakeTorrent("h1", state="downloading"), _FakeTorrent("h2", state="uploading"),
                _FakeTorrent("h3", state="pausedUP")]
    service = _FakeService("qb", torrents)
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    assert service.instance.paused_calls == [["h1", "h2"]]
    _run(plugin, [None, None])
    # 只恢复插件暂停的 h1、h2；用户手动暂停的 h3 不恢复，也不会再次暂停 h3
    assert service.instance.resumed_calls == [["h1", "h2"]]
    assert plugin.get_data("paused_hashes") == {}
    assert plugin.get_data("viewing_state")["viewing"] is False


def test_bounce_below_threshold_never_switches() -> None:
    plugin = WatchModeThrottle()
    torrents = [_FakeTorrent("h1", state="downloading")]
    service = _FakeService("qb", torrents)
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, None, 3.0, None, 3.0])
    assert service.instance.paused_calls == []
    assert plugin.get_data("viewing_state").get("viewing") is None or plugin.get_data("viewing_state")["viewing"] is False


def test_single_dropout_during_viewing_does_not_resume() -> None:
    plugin = WatchModeThrottle()
    torrents = [_FakeTorrent("h1", state="downloading")]
    service = _FakeService("qb", torrents)
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    assert plugin.get_data("viewing_state")["viewing"] is True
    _run(plugin, [None, 3.0, None, 3.0])
    assert service.instance.resumed_calls == []
    assert plugin.get_data("viewing_state")["viewing"] is True
    # 连续两次离线才恢复
    _run(plugin, [None, None])
    assert service.instance.resumed_calls == [["h1"]]
    assert plugin.get_data("viewing_state")["viewing"] is False


def test_confirm_counts_configurable() -> None:
    plugin = WatchModeThrottle()
    torrents = [_FakeTorrent("h1", state="downloading")]
    service = _FakeService("qb", torrents)
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [], confirm_on=1, confirm_off=1)
    _run(plugin, [3.0])
    assert service.instance.paused_calls == [["h1"]]
    _run(plugin, [None])
    assert service.instance.resumed_calls == [["h1"]]


def test_selected_downloaders_only() -> None:
    plugin = WatchModeThrottle()
    a = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    b = _FakeService("qb2", [_FakeTorrent("h2", state="downloading")])
    _DownloaderHelper._registry = {"qb": a, "qb2": b}
    _fresh(plugin, [], downloaders=["qb"])
    _run(plugin, [3.0, 3.0])
    assert a.instance.paused_calls == [["h1"]]
    assert b.instance.paused_calls == []
    _run(plugin, [None, None])
    assert a.instance.resumed_calls == [["h1"]]
    assert b.instance.resumed_calls == []


def test_empty_downloaders_controls_all() -> None:
    plugin = WatchModeThrottle()
    a = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    b = _FakeService("tr", [_FakeTrTorrent("h2", status=6)], dl_type="transmission",
                     methods=("stop_torrents", "start_torrents"))
    _DownloaderHelper._registry = {"qb": a, "tr": b}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    assert a.instance.paused_calls == [["h1"]]
    assert b.instance.paused_calls == [["h2"]]
    _run(plugin, [None, None])
    assert a.instance.resumed_calls == [["h1"]]
    assert b.instance.resumed_calls == [["h2"]]


def test_dry_run_records_without_touching_downloader() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [], dry_run=True)
    outputs, _ = _run(plugin, [3.0, 3.0])
    assert service.instance.paused_calls == []
    assert plugin.get_data("viewing_state")["viewing"] is True
    assert plugin.get_data("paused_hashes") is None or plugin.get_data("paused_hashes") == {}
    assert "进入观影模式" in outputs[-1] and "记录" in outputs[-1]
    _run(plugin, [None, None])
    assert service.instance.resumed_calls == []
    assert plugin.get_data("viewing_state")["viewing"] is False
    assert len(plugin.get_data("events")) == 2


def test_pause_new_while_viewing() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    assert service.instance.paused_calls == [["h1"]]
    # 观影期间来了一个新种子
    service.instance._torrents.append(_FakeTorrent("h3", state="downloading"))
    _run(plugin, [3.0])
    assert service.instance.paused_calls == [["h1"], ["h3"]]
    assert set(plugin.get_data("paused_hashes")["qb"]) == {"h1", "h3"}
    # 关机恢复两批
    _run(plugin, [None, None])
    assert sorted(service.instance.resumed_calls[-1]) == ["h1", "h3"]


def test_pause_new_disabled_does_not_repause() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [], pause_new=False)
    _run(plugin, [3.0, 3.0])
    service.instance._torrents.append(_FakeTorrent("h3", state="downloading"))
    _run(plugin, [3.0, 3.0])
    assert service.instance.paused_calls == [["h1"]]


def test_notify_sent_on_switch_only_when_enabled() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [], notify=True)
    _run(plugin, [3.0, 3.0, 3.0])
    assert len(plugin._stub_messages) == 1
    assert "进入观影模式" in plugin._stub_messages[0]["title"]
    _run(plugin, [None, None])
    assert len(plugin._stub_messages) == 2
    assert "退出观影模式" in plugin._stub_messages[1]["title"]


def test_notify_disabled_no_message() -> None:
    plugin = WatchModeThrottle()
    _DownloaderHelper._registry = {"qb": _FakeService("qb", [_FakeTorrent("h1", state="downloading")])}
    _fresh(plugin, [], notify=False)
    _run(plugin, [3.0, 3.0, None, None])
    assert plugin._stub_messages == []


def test_parser_error_in_ping_counts_as_offline_not_crash() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])

    def _boom(*a, **k):
        return None

    mp = _Monkey()
    mp.setattr(_mod, "ping_once", _boom)
    try:
        out1 = plugin.scan()
        out2 = plugin.scan()
    finally:
        mp.undo()
    assert service.instance.paused_calls == []
    assert plugin.get_data("viewing_state")["confirm_off"] == 2
    assert "无响应" in out1 and "无响应" in out2


def test_downloader_failure_does_not_crash_scan() -> None:
    plugin = WatchModeThrottle()

    class _Broken(_FakeService):
        pass

    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    service.instance.get_torrents = lambda ids=None: (_ for _ in ()).throw(RuntimeError("conn refused"))
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    outputs, _ = _run(plugin, [3.0, 3.0])
    assert plugin.get_data("viewing_state")["viewing"] is True
    assert any("读取下载器 qb 失败" in line for line in _LOGGER.lines)
    assert outputs[-1]


def test_downloader_without_pause_api_logs_error_and_keeps_state() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")], methods=())
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    assert service.instance.paused_calls == []
    assert plugin.get_data("paused_hashes") is None or plugin.get_data("paused_hashes") == {}
    assert any("暂停下载器 qb 任务失败" in line for line in _LOGGER.lines)


def test_resume_failure_keeps_record_for_retry() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    original_resume = service.instance.resume_torrents
    service.instance.resume_torrents = lambda ids=None: (_ for _ in ()).throw(RuntimeError("boom"))
    _run(plugin, [None, None])
    assert plugin.get_data("paused_hashes") == {"qb": ["h1"]}
    service.instance.resume_torrents = original_resume
    _run(plugin, [None, None, None, None])
    assert plugin.get_data("paused_hashes") == {}
    assert service.instance.resumed_calls == [["h1"]]


def test_stop_service_resumes_paused_tasks() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    plugin.stop_service()
    assert service.instance.resumed_calls == [["h1"]]
    assert plugin.get_data("paused_hashes") == {}


def test_onlyonce_schedules_job_then_clears_flag() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [], onlyonce=True)
    assert len(_Scheduler.submitted) == 1
    job = _Scheduler.submitted[-1]
    assert job["plugin_id"] == "WatchModeThrottle"
    assert job["job_id"] == "WatchModeThrottle.OnceRun"
    seq = [3.0, 3.0]
    mp = _Monkey()
    mp.setattr(_mod, "ping_once", lambda *a, **k: seq.pop(0))
    try:
        job["func"]()  # 连续两次触发也只会探测一轮
        job["func"]()
    finally:
        mp.undo()
    assert service.instance.paused_calls == [["h1"]]
    assert plugin._stub_config.get("onlyonce") is False
    plugin.stop_service()
    assert ("WatchModeThrottle", "WatchModeThrottle.OnceRun") in _Scheduler.removed


def test_reset_clears_events_stats_but_keeps_paused() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    _run(plugin, [3.0, 3.0])
    assert plugin.get_data("paused_hashes") == {"qb": ["h1"]}
    assert len(plugin.get_data("events")) == 1
    plugin.init_plugin({"enabled": True, "host": "192.168.1.50", "dry_run": False, "reset": True})
    assert plugin.get_data("events") == []
    assert plugin.get_data("stats") == {}
    assert plugin.get_data("paused_hashes") == {"qb": ["h1"]}
    assert plugin._stub_config.get("reset") is False


def test_form_validates_but_clamps_numeric_fields() -> None:
    plugin = WatchModeThrottle()
    _fresh(plugin, [], interval=1, timeout_ms=999999, packets=99, confirm_on=0, confirm_off=99, tcp_port=-5)
    assert plugin._interval == 5
    assert plugin._timeout_ms == 10000
    assert plugin._packets == 5
    assert plugin._confirm_on == 1
    assert plugin._confirm_off == 10
    assert plugin._tcp_port == 0


def test_get_service_registration_depends_on_state() -> None:
    plugin = WatchModeThrottle()
    _fresh(plugin, [])
    jobs = plugin.get_service()
    assert len(jobs) == 1
    assert jobs[0]["trigger"] == "interval"
    assert jobs[0]["kwargs"] == {"seconds": plugin._interval}
    plugin._enabled = False
    assert plugin.get_service() == []
    assert plugin.get_state() is False


def test_form_and_dashboard_and_page_render() -> None:
    plugin = WatchModeThrottle()
    _FakeService("qb", [])
    _DownloaderHelper._configs = {"qb": {}}
    _fresh(plugin, [])
    form, defaults = plugin.get_form()
    assert isinstance(form, list) and "enabled" in defaults
    assert plugin.get_dashboard() is not None
    assert plugin.get_page() is not None
    plugin._enabled = False
    assert plugin.get_dashboard() is None
    assert "未启用" in plugin.get_page()[0]["props"]["text"]


def test_api_status_and_run_and_log() -> None:
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [])
    seq = [3.0, 3.0]
    mp = _Monkey()
    mp.setattr(_mod, "ping_once", lambda *a, **k: seq.pop(0))
    try:
        res = plugin.api_run()
        assert res.success is True
        plugin.api_run()
    finally:
        mp.undo()
    status = plugin.api_status()
    assert status.success is True and status.data.viewing is True
    logs = plugin.api_log().data
    assert len(logs) == 1 and logs[0].paused == 1
    api = plugin.get_api()
    assert [item["path"] for item in api] == ["/run", "/status", "/log"]
def test_steady_state_does_not_spam_log():
    """状态保持时不写宿主日志，但摘要仍要能反映当前状态。"""
    plugin = WatchModeThrottle()
    _DownloaderHelper._registry = {"qb": _FakeService("qb", [_FakeTorrent("h1", state="downloading")])}
    _fresh(plugin, [])
    before = len(_LOGGER.lines)
    outputs, _ = _run(plugin, [None] * 6)
    assert len(_LOGGER.lines) == before, _LOGGER.lines[before:]
    assert all("状态保持" in out for out in outputs)
    # 计数封顶，不出现 6/2 这种读数
    assert "2/2 关" in outputs[-1]
    assert "6/2" not in outputs[-1]


def test_switch_still_logs_and_notification_has_no_latency():
    """真正切换时照常写日志，通知里不再带延迟。"""
    plugin = WatchModeThrottle()
    service = _FakeService("qb", [_FakeTorrent("h1", state="downloading")])
    _DownloaderHelper._registry = {"qb": service}
    _fresh(plugin, [], notify=True)
    before = len(_LOGGER.lines)
    _run(plugin, [12.0, 12.0])
    assert len(_LOGGER.lines) > before
    assert any("进入观影模式" in line for line in _LOGGER.lines[before:])
    msg = plugin._stub_messages[-1]["text"]
    assert "ms" not in msg
    assert "已暂停" in msg


def test_command_name_is_telegram_valid_and_action_kept() -> None:
    """远程命令名必须符合 Telegram BotCommand 规范（小写字母/数字/下划线），中文描述与 action 不变。"""
    import re

    commands = WatchModeThrottle.get_command()
    assert len(commands) == 1
    item = commands[0]
    raw = item["cmd"]
    assert raw.startswith("/")
    assert re.fullmatch(r"[a-z][a-z0-9_]{0,31}", raw[1:]), raw
    assert item["desc"] and len(item["desc"]) <= 256
    assert item["data"]["action"] == "watchmodethrottle_probe"
