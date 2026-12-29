"""观影模式限速插件 WatchModeThrottle（Ping 探测器 + 下载器全暂停）。

通过周期性 ping 家庭网络里的机顶盒 / 电视盒子判断观影状态：
- 机顶盒开机（ping 通）→ 暂停下载器中所有任务，把带宽让给观影；
- 机顶盒关机 / 待机（ping 不通）→ 恢复之前被本插件暂停的所有任务。

设计要点：
- 只碰自己暂停过的任务：开机暂停前先记录被暂停的种子 hash 与下载器，
  关机后只恢复这批 hash，用户手动暂停的任务不会被误启动；
- 双向去抖动：连续 N 次探测结果一致才切换状态，避免待机后短暂应答、
  Wi-Fi 掉线等原因造成任务反复暂停 / 恢复；
- 探测失败（网络异常、目标不存在）不会误判为关机，只有明确的
  「目标不可达」计数达标才切换；
- 默认试运行（只记录，不真正暂停），确认日志与详情页状态无误后再关闭；
- 插件停用 / 卸载时自动恢复被暂停的任务，避免下载器停留在全暂停状态。
"""

import os
import platform
import re
import socket
import struct
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel

from app import schemas
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper

# 事件日志保留条数
_MAX_EVENTS = 200
# 探测方式
PROBE_MODES = ("auto", "icmp", "system", "tcp")
# 默认 ping 次数（单次探测发几个包，任一成功即视为可达）
_DEFAULT_PACKETS = 2
# 已暂停任务的持久化 key
KEY_PAUSED = "paused_hashes"
KEY_STATE = "viewing_state"
KEY_EVENTS = "events"
KEY_STATS = "stats"

# qBittorrent 视为「已暂停」的状态名
_QB_PAUSED_STATES = {"pauseddl", "pausedup", "stoppeddl", "stoppedup", "paused"}
# Transmission 视为「已暂停」的状态值（0 = 停止）
_TR_STOPPED_STATES = {"0", "stopped"}


def _checksum(data: bytes) -> int:
    """计算 ICMP 报文的 RFC1071 校验和。"""
    if len(data) % 2:
        data += b"\x00"
    total = 0
    for index in range(0, len(data), 2):
        total += (data[index] << 8) + data[index + 1]
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def icmp_ping(host: str, timeout: float = 1.0, packets: int = _DEFAULT_PACKETS) -> Optional[float]:
    """纯 Python ICMP echo 探测，返回最小往返毫秒数；不可达返回 None。

    需要原始套接字权限（容器内通常具备），权限不足时抛 PermissionError，
    由 ping_once 回退到系统 ping 命令。
    """
    try:
        target = socket.gethostbyname(host)
    except OSError:
        return None
    identifier = os.getpid() & 0xFFFF
    best: Optional[float] = None
    with socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP) as sock:
        sock.settimeout(max(0.05, float(timeout)))
        for seq in range(1, max(1, int(packets)) + 1):
            payload = struct.pack("!d", time.time())
            header = struct.pack("!BBHHH", 8, 0, 0, identifier, seq)
            packet = header + payload
            packet = struct.pack("!BBHHH", 8, 0, _checksum(packet), identifier, seq) + payload
            try:
                started = time.time()
                sock.sendto(packet, (target, 0))
                deadline = started + max(0.05, float(timeout))
                while time.time() < deadline:
                    sock.settimeout(max(0.01, deadline - time.time()))
                    raw, _addr = sock.recvfrom(2048)
                    ip_header_len = (raw[0] & 0x0F) * 4
                    icmp = raw[ip_header_len:]
                    if len(icmp) < 8:
                        continue
                    msg_type, _code, _ck, recv_id, _recv_seq = struct.unpack("!BBHHH", icmp[:8])
                    if msg_type == 0 and recv_id == identifier:
                        elapsed = (time.time() - started) * 1000
                        best = elapsed if best is None else min(best, elapsed)
                        break
            except (socket.timeout, TimeoutError):
                continue
            except OSError as err:
                if getattr(err, "errno", None) in (1, 13):
                    raise PermissionError(str(err)) from err
                continue
    return best


def system_ping(host: str, timeout: float = 1.0) -> Optional[float]:
    """调用系统 ping 命令探测，返回耗时毫秒；不可达返回 None。"""
    if platform.system().lower().startswith("win"):
        command = ["ping", "-n", "1", "-w", str(int(max(1, timeout) * 1000)), host]
    else:
        command = ["ping", "-c", "1", "-W", str(max(1, int(round(timeout)))), host]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=max(2.0, timeout + 3),
                                   check=False)
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None
    if completed.returncode != 0:
        return None
    text = (completed.stdout or b"").decode("utf-8", "replace")
    # Linux: time=0.123 ms；Windows: 时间=1ms / 时间<1ms / time=1ms
    match = re.search(r"(?:time|时间)[=<]\s*([\d.]+)\s*ms", text)
    return float(match.group(1)) if match else 0.0


def tcp_ping(host: str, port: int, timeout: float = 1.0) -> Optional[float]:
    """TCP 连接探测（机顶盒开放端口时可用），返回建连毫秒；不可达返回 None。"""
    if not port:
        return None
    started = time.time()
    try:
        with socket.create_connection((host, int(port)), timeout=max(0.05, timeout)):
            return (time.time() - started) * 1000
    except OSError:
        return None


def ping_once(host: str, timeout: float = 1.0, port: int = 0, mode: str = "auto",
              packets: int = _DEFAULT_PACKETS) -> Optional[float]:
    """按配置的探测方式判断目标是否在线，返回往返毫秒；不在线返回 None。"""
    host = (host or "").strip()
    if not host:
        return None
    mode = mode if mode in PROBE_MODES else "auto"
    if mode == "tcp":
        return tcp_ping(host, port, timeout)
    if mode == "system":
        return system_ping(host, timeout)
    if mode == "icmp":
        try:
            return icmp_ping(host, timeout, packets)
        except PermissionError:
            return system_ping(host, timeout)
    # auto：ICMP → 系统 ping → TCP（配置了端口才试）
    try:
        latency = icmp_ping(host, timeout, packets)
    except PermissionError:
        latency = system_ping(host, timeout)
    except OSError:
        latency = None
    if latency is not None:
        return latency
    latency = tcp_ping(host, port, timeout)
    return latency


def torrent_state(torrent: Any, dl_type: str) -> str:
    """读取种子状态文本（统一小写）。"""
    keys = ("state",) if dl_type == "qbittorrent" else ("status", "state")
    for key in keys:
        try:
            value = torrent.get(key) if dl_type == "qbittorrent" else getattr(torrent, key, None)
        except Exception:  # noqa: BLE001
            value = None
        if value is None or value == "":
            continue
        return str(value).strip().lower()
    return ""


def torrent_hash(torrent: Any, dl_type: str) -> str:
    """读取种子 hash：qBittorrent 用 hash，Transmission 用 hashString。"""
    try:
        if dl_type == "qbittorrent":
            return str(torrent.get("hash") or "")
        return str(getattr(torrent, "hashString", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def torrent_name(torrent: Any, dl_type: str) -> str:
    """读取种子标题。"""
    try:
        if dl_type == "qbittorrent":
            return str(torrent.get("name") or "")
        return str(getattr(torrent, "name", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def is_paused(torrent: Any, dl_type: str) -> bool:
    """判断种子是否处于暂停 / 停止状态。"""
    state = torrent_state(torrent, dl_type)
    if dl_type == "qbittorrent":
        return state in _QB_PAUSED_STATES or "paused" in state or state.startswith("stopped")
    return state in _TR_STOPPED_STATES or state.startswith("stopped")


def call_first(instance: Any, methods: Tuple[str, ...], ids: Optional[List[str]] = None) -> bool:
    """按顺序尝试实例上的方法，命中并用给定 ids 调用成功后返回 True。"""
    for method in methods:
        func = getattr(instance, method, None)
        if not callable(func):
            continue
        try:
            result = func(ids=ids) if ids is not None else func()
        except TypeError:
            try:
                result = func(ids) if ids is not None else func()
            except Exception:  # noqa: BLE001
                continue
        except Exception:  # noqa: BLE001
            continue
        if result is None or result:
            return True
    return False


class StatusData(BaseModel):
    """插件状态接口的业务数据。"""

    enabled: bool
    dry_run: bool
    host: str
    viewing: bool
    online: bool
    latency_ms: float
    paused_total: int
    switches: int
    last_check: str
    last_switch: str


class SwitchEvent(BaseModel):
    """一次状态切换事件。"""

    time: str
    from_state: str
    to_state: str
    latency_ms: float
    paused: int
    resumed: int
    dry_run: bool


class WatchModeThrottle(_PluginBase):
    """观影模式限速插件：机顶盒开机时暂停下载器全部任务，关机后恢复。"""

    plugin_name = "观影模式限速"
    plugin_desc = ("按 ping 间隔循环探测家里的机顶盒是否开机，开机时暂停下载器全部任务给观影让带宽，"
                   "关机或待机后自动恢复之前被暂停的任务。")
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.2"
    plugin_author = "389377616"
    author_url = "https://github.com/389377616"
    plugin_config_prefix = "watchmodethrottle_"
    plugin_order = 23
    auth_level = 2

    _enabled: bool = False
    _host: str = ""
    _probe_mode: str = "auto"
    _tcp_port: int = 0
    _interval: int = 30
    _timeout_ms: int = 1000
    _packets: int = _DEFAULT_PACKETS
    _confirm_on: int = 2
    _confirm_off: int = 2
    _downloaders: List[str] = []
    _pause_new: bool = True
    _dry_run: bool = True
    _notify: bool = True
    _onlyonce: bool = False
    _reset: bool = False

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置；允许重复调用，不清空已记录的暂停清单。"""
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._host = str(config.get("host") or "").strip()
        self._probe_mode = str(config.get("probe_mode") or "auto").strip().lower()
        if self._probe_mode not in PROBE_MODES:
            self._probe_mode = "auto"
        self._tcp_port = self.__bounded_int(config.get("tcp_port"), 0, 0, 65535)
        self._interval = self.__bounded_int(config.get("interval"), 30, 5, 3600)
        self._timeout_ms = self.__bounded_int(config.get("timeout_ms"), 1000, 100, 10000)
        self._packets = self.__bounded_int(config.get("packets"), _DEFAULT_PACKETS, 1, 5)
        self._confirm_on = self.__bounded_int(config.get("confirm_on"), 2, 1, 10)
        self._confirm_off = self.__bounded_int(config.get("confirm_off"), 2, 1, 10)
        self._downloaders = [str(name) for name in (config.get("downloaders") or []) if name]
        self._pause_new = bool(config.get("pause_new", True))
        self._dry_run = bool(config.get("dry_run", True))
        self._notify = bool(config.get("notify", True))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._reset = bool(config.get("reset", False))
        if self._reset:
            self.__reset_runtime_data(config)
        if self._onlyonce:
            self.__schedule_once_run(config)

    def get_state(self) -> bool:
        """返回插件是否启用且已配置探测目标。"""
        return bool(self._enabled and self._host)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """注册远程命令：立即探测一次。"""
        return [
            {
                "cmd": "/watch_mode_probe",
                "event": EventType.PluginAction,
                "desc": "立即探测一次机顶盒状态",
                "category": "插件命令",
                "data": {"action": "watchmodethrottle_probe"},
            }
        ]

    @eventmanager.register(EventType.PluginAction)
    def run_command(self, event: Event) -> None:
        """响应远程命令并推送本轮结果。"""
        if not event or not isinstance(event.event_data, dict):
            return
        if event.event_data.get("action") != "watchmodethrottle_probe":
            return
        summary = self.scan()
        self.post_message(
            channel=None,
            title="【观影模式限速】手动探测",
            text=summary,
            userid=event.event_data.get("user"),
        )

    def get_api(self) -> List[Dict[str, Any]]:
        """注册插件 API：手动探测、状态与日志查询。"""
        return [
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即探测一次机顶盒状态",
                "response_model": schemas.Response[Dict[str, str]],
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询观影模式状态",
                "response_model": schemas.Response[StatusData],
            },
            {
                "path": "/log",
                "endpoint": self.api_log,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询最近切换日志",
                "response_model": schemas.Response[List[SwitchEvent]],
            },
        ]

    def api_run(self) -> schemas.Response:
        """手动触发一次探测，返回汇总文本。"""
        return schemas.Response(success=True, data={"summary": self.scan()})

    def api_status(self) -> schemas.Response[StatusData]:
        """返回当前状态与统计。"""
        state = self.__load_viewing_state()
        stats = self.__load_stats()
        return schemas.Response(success=True, data=StatusData(
            enabled=self._enabled,
            dry_run=self._dry_run,
            host=self._host,
            viewing=bool(state.get("viewing")),
            online=bool(state.get("online")),
            latency_ms=float(state.get("latency_ms") or 0.0),
            paused_total=self.__paused_count(),
            switches=int(stats.get("switches") or 0),
            last_check=str(state.get("last_check") or ""),
            last_switch=str(state.get("last_switch") or ""),
        ))

    def api_log(self) -> schemas.Response[List[SwitchEvent]]:
        """返回最近的状态切换日志。"""
        return schemas.Response(success=True, data=[
            SwitchEvent(
                time=str(entry.get("time") or ""),
                from_state=str(entry.get("from_state") or ""),
                to_state=str(entry.get("to_state") or ""),
                latency_ms=float(entry.get("latency_ms") or 0.0),
                paused=int(entry.get("paused") or 0),
                resumed=int(entry.get("resumed") or 0),
                dry_run=bool(entry.get("dry_run")),
            )
            for entry in reversed(self.__load_events())
        ])

    def get_service(self) -> List[Dict[str, Any]]:
        """注册按秒循环的探测服务。"""
        if not self.get_state():
            return []
        return [
            {
                "id": f"{self.__class__.__name__}.Probe",
                "name": "观影模式探测",
                "trigger": "interval",
                "func": self.scan,
                "kwargs": {"seconds": self._interval},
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
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "enabled", "label": "启用插件"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "dry_run", "label": "试运行（只记录不暂停）"}}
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
                                     "props": {"model": "host", "label": "机顶盒地址（IP 或主机名）",
                                               "placeholder": "192.168.1.50",
                                               "hint": "建议在路由器给机顶盒绑定固定 IP/Hostname，"
                                                       "开机时能 ping 通、关机或待机时 ping 不通"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "interval", "label": "探测间隔(秒)",
                                               "placeholder": "30"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSelect",
                                     "props": {"model": "probe_mode", "label": "探测方式",
                                               "items": [
                                                   {"title": "自动（ICMP 优先，回退 TCP）", "value": "auto"},
                                                   {"title": "仅 ICMP（原始套接字）", "value": "icmp"},
                                                   {"title": "系统 ping 命令", "value": "system"},
                                                   {"title": "TCP 端口连接", "value": "tcp"},
                                               ]}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "timeout_ms", "label": "单次探测超时(毫秒)",
                                               "placeholder": "1000"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "packets", "label": "每次发送 ping 包数",
                                               "placeholder": "2",
                                               "hint": "任一包有回包即视为在线，减少待机误判"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "tcp_port", "label": "TCP 探测端口（可空）",
                                               "placeholder": "80",
                                               "hint": "探测方式为 TCP / 自动回退时使用"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSelect",
                                     "props": {"model": "downloaders", "label": "受控下载器（空=全部）",
                                               "items": downloader_items, "multiple": True,
                                               "chips": True, "multipleHint": "留空表示暂停全部下载器"}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "confirm_on", "label": "开机确认次数",
                                               "placeholder": "2",
                                               "hint": "连续 N 次探测到在线才判定开机"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VTextField",
                                     "props": {"model": "confirm_off", "label": "关机确认次数",
                                               "placeholder": "2",
                                               "hint": "连续 N 次探测不到才判定关机"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "pause_new", "label": "开机期间暂停新任务"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "notify", "label": "发送切换通知"}}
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
                                    {"component": "VSwitch",
                                     "props": {"model": "onlyonce", "label": "立即探测一次",
                                               "hint": "保存后延迟几秒探测一轮，完成后自动关闭"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {"component": "VSwitch",
                                     "props": {"model": "reset", "label": "数据重置",
                                               "hint": "清空探测统计与切换日志（不清空暂停清单），完成后自动关闭"}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {"type": "info", "variant": "tonal", "class": "mt-4",
                                  "text": "判定逻辑：机顶盒 ping 通 → 暂停所有种子给观影让带宽；"
                                          "ping 不通 → 只恢复本插件暂停过的种子，用户手动暂停的任务不受影响。"},
                    },
                ],
            }
        ], {
            "enabled": False,
            "host": "",
            "probe_mode": "auto",
            "tcp_port": 0,
            "interval": 30,
            "timeout_ms": 1000,
            "packets": _DEFAULT_PACKETS,
            "confirm_on": 2,
            "confirm_off": 2,
            "downloaders": [],
            "pause_new": True,
            "dry_run": True,
            "notify": True,
            "onlyonce": False,
            "reset": False,
        }

    def get_page(self) -> List[dict]:
        """返回插件详情页：状态卡片 + 切换日志 + 暂停清单。"""
        if not self._enabled:
            return [
                {"component": "VAlert",
                 "props": {"type": "warning", "variant": "tonal",
                           "text": "插件未启用，请先在配置中启用。"}}
            ]
        state = self.__load_viewing_state()
        stats = self.__load_stats()
        viewing = bool(state.get("viewing"))
        mode_text = "试运行（只记录不暂停）" if self._dry_run else "正式暂停"
        content: List[dict] = [
            {
                "component": "VRow",
                "content": [
                    self.__card("观影模式", "观影中" if viewing else "空闲", "mdi-television", 4, 2),
                    self.__card("机顶盒", state.get("online") and "在线" or "离线", "mdi-access-point", 4, 2),
                    self.__card("延迟", f"{float(state.get('latency_ms') or 0):.0f} ms", "mdi-speedometer", 4, 2),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    self.__card("暂停任务", str(self.__paused_count()), "mdi-pause-circle-outline", 4, 2),
                    self.__card("累计切换", str(int(stats.get("switches") or 0)), "mdi-swap-horizontal", 4, 2),
                    self.__card("累计暂停任务", str(int(stats.get("paused_total") or 0)),
                                "mdi-download-off", 4, 2),
                ],
            },
        ]
        content.append({
            "component": "VAlert",
            "props": {"type": "info" if self._dry_run else "success", "variant": "tonal",
                      "text": f"探测目标：{state.get('target') or self._host or '未配置'}；"
                              f"当前模式：{mode_text}；最近探测：{state.get('last_check') or '—'}；"
                              f"最近切换：{state.get('last_switch') or '—'}。"},
        })
        paused = self.__load_paused()
        if paused:
            rows: List[dict] = []
            for downloader, hashes in paused.items():
                for info_hash in hashes[:200]:
                    rows.append({
                        "component": "tr",
                        "content": [
                            {"component": "td", "text": str(downloader)},
                            {"component": "td", "text": str(info_hash)[:16]},
                        ],
                    })
            content.append({
                "component": "VTable",
                "props": {"density": "compact", "class": "mt-4"},
                "content": [
                    {"component": "thead", "content": [
                        {"component": "tr", "content": [
                            {"component": "th", "text": "下载器"},
                            {"component": "th", "text": "暂停种子 hash"},
                        ]},
                    ]},
                    {"component": "tbody", "content": rows},
                ],
            })
        events = self.__load_events()[-30:]
        if events:
            event_rows: List[dict] = []
            for entry in reversed(events):
                event_rows.append({
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(entry.get("time") or "")},
                        {"component": "td",
                         "text": f"{entry.get('from_state') or '—'} → {entry.get('to_state') or '—'}"
                                 f"{'（试运行）' if entry.get('dry_run') else ''}"},
                        {"component": "td", "text": f"{float(entry.get('latency_ms') or 0):.0f} ms"},
                        {"component": "td", "text": str(int(entry.get("paused") or 0))},
                        {"component": "td", "text": str(int(entry.get("resumed") or 0))},
                    ],
                })
            content.append({
                "component": "VTable",
                "props": {"density": "compact", "class": "mt-4"},
                "content": [
                    {"component": "thead", "content": [
                        {"component": "tr", "content": [
                            {"component": "th", "text": "时间"},
                            {"component": "th", "text": "切换"},
                            {"component": "th", "text": "延迟"},
                            {"component": "th", "text": "暂停"},
                            {"component": "th", "text": "恢复"},
                        ]},
                    ]},
                    {"component": "tbody", "content": event_rows},
                ],
            })
        return content

    def get_dashboard(self, key: str = "", **kwargs: Any) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        """返回首页仪表板：观影状态与最近切换。"""
        if not self.get_state():
            return None
        state = self.__load_viewing_state()
        viewing = bool(state.get("viewing"))
        content: List[dict] = [
            {
                "component": "VRow",
                "content": [
                    self.__card("观影模式", "观影中" if viewing else "空闲", "mdi-television", 6, 3),
                    self.__card("暂停任务", str(self.__paused_count()), "mdi-pause-circle-outline", 6, 3),
                ],
            }
        ]
        events = self.__load_events()[-1:]
        if events:
            entry = events[0]
            content.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis mt-2"},
                "text": f"最近切换：{entry.get('time', '')[5:16]} "
                        f"{entry.get('from_state') or '—'} → {entry.get('to_state') or '—'}，"
                        f"暂停 {int(entry.get('paused') or 0)} / 恢复 {int(entry.get('resumed') or 0)}"
                        f"{'（试运行）' if entry.get('dry_run') else ''}",
            })
        return (
            {"cols": 12, "sm": 6, "md": 6},
            {"title": "观影模式限速", "subtitle": "机顶盒开机时暂停下载器全部任务",
             "refresh": 60, "border": True},
            content,
        )

    def stop_service(self) -> None:
        """插件停止时恢复被本插件暂停的任务，取消待执行的一次性探测。"""
        try:
            from app.sdk import scheduler as scheduler_sdk

            scheduler_sdk.remove_plugin_once_job(
                self.__class__.__name__,
                f"{self.__class__.__name__}.OnceRun",
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            if not self._dry_run:
                resumed = self.__resume_all(force=True)
                if resumed:
                    logger.info(f"观影模式限速：插件停止，恢复 {resumed} 个被暂停的任务")
        except Exception as err:  # noqa: BLE001
            logger.error(f"观影模式限速：插件停止时恢复任务失败：{err}")
        return None

    def scan(self, **kwargs: Any) -> str:
        """执行一次探测，按确认次数切换观影模式并暂停 / 恢复任务。返回本轮摘要。"""
        if not self._enabled:
            return "插件未启用"
        if not self._host:
            return "未配置机顶盒地址"
        started = time.time()
        latency = ping_once(
            self._host,
            timeout=self._timeout_ms / 1000.0,
            port=self._tcp_port,
            mode=self._probe_mode,
            packets=self._packets,
        )
        online = latency is not None
        state = self.__load_viewing_state()
        previously_online = state.get("online")
        # 去抖动计数：同一结果累计，结果翻转立即清零重计
        if online:
            state["confirm_on"] = int(state.get("confirm_on") or 0) + 1
            state["confirm_off"] = 0
        else:
            state["confirm_off"] = int(state.get("confirm_off") or 0) + 1
            state["confirm_on"] = 0
        # 计数封顶到确认次数，避免长时间空闲时出现 20/2 这种无意义的大数字
        state["confirm_on"] = min(int(state["confirm_on"]), self._confirm_on)
        state["confirm_off"] = min(int(state["confirm_off"]), self._confirm_off)
        state["online"] = online
        state["latency_ms"] = round(latency or 0.0, 2)
        state["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S")
        state["target"] = self._host
        viewing = bool(state.get("viewing"))
        lines: List[str] = []
        quiet = True
        latency_text = f"{latency:.0f} ms" if latency is not None else "无响应"

        if not viewing and int(state["confirm_on"]) >= self._confirm_on:
            # 判定开机：暂停全部任务
            paused = self.__pause_all()
            state["viewing"] = True
            state["since"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.__record_switch("空闲", "观影中", latency, paused, 0, dry_run=self._dry_run)
            lines.append(f"检测到机顶盒在线（{latency_text}），进入观影模式："
                         f"{'记录' if self._dry_run else '暂停'} {paused} 个任务")
            quiet = False
            self.__notify("进入观影模式", f"{'机顶盒在线，' if not self._dry_run else ''}"
                                    f"{'试运行：本应暂停' if self._dry_run else '已暂停'} {paused} 个下载任务。")
        elif viewing and int(state["confirm_off"]) >= self._confirm_off:
            # 判定关机：恢复之前暂停的任务
            resumed = self.__resume_all()
            state["viewing"] = False
            state["since"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.__record_switch("观影中", "空闲", latency, 0, resumed, dry_run=self._dry_run)
            lines.append(f"机顶盒已离线（{latency_text}），退出观影模式："
                         f"{'记录' if self._dry_run else '恢复'} {resumed} 个任务")
            quiet = False
            self.__notify("退出观影模式", f"{'机顶盒已离线，' if not self._dry_run else ''}"
                                    f"{'试运行：本应恢复' if self._dry_run else '已恢复'} {resumed} 个下载任务。")
        elif viewing and self._pause_new and not self._dry_run:
            # 观影期间新加入的种子也暂停，保证观影体验
            extra = self.__pause_all()
            if extra:
                lines.append(f"观影期间补暂停新任务 {extra} 个")
                quiet = False
        else:
            lines.append(f"机顶盒{'在线' if online else '离线'}（{latency_text}），"
                         f"状态保持：{'观影中' if viewing else '空闲'}"
                         f"（确认 {state['confirm_on']}/{self._confirm_on} 开、"
                         f"{state['confirm_off']}/{self._confirm_off} 关）")
            # 上一轮恢复失败时清单会保留，空闲状态下每轮重试，避免任务卡在暂停态
            if not viewing and not self._dry_run and self.__paused_count():
                retried = self.__resume_all()
                if retried:
                    lines.append(f"重试恢复 {retried} 个上次未恢复成功的任务")
                    quiet = False
        self.save_data(KEY_STATE, state)
        stats = self.__load_stats()
        stats["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        stats["last_elapsed_ms"] = round((time.time() - started) * 1000, 1)
        self.save_data(KEY_STATS, stats)
        summary = "；".join(lines)
        # 状态保持时只更新数据不刷日志，避免机顶盒长期离线 / 未观影时每轮都写一行
        if lines and not quiet:
            logger.info(f"观影模式限速：{summary}")
        return summary

    def __pause_all(self) -> int:
        """暂停受控下载器中的全部未暂停任务，返回本次暂停的任务数。"""
        helper = DownloaderHelper()
        services = helper.get_services()
        if self._downloaders:
            selected = {name: service for name, service in services.items() if name in self._downloaders}
        else:
            selected = dict(services)
        paused = self.__load_paused()
        count = 0
        for name, service in selected.items():
            instance = getattr(service, "instance", None)
            if instance is None:
                continue
            try:
                if instance.is_inactive():
                    logger.warning(f"观影模式限速：下载器 {name} 未连接，跳过")
                    continue
            except Exception:  # noqa: BLE001
                pass
            dl_type = str(getattr(service, "type", "") or "")
            try:
                torrents, error = instance.get_torrents()
            except Exception as err:  # noqa: BLE001
                logger.warning(f"观影模式限速：读取下载器 {name} 失败：{err}")
                continue
            if error or torrents is None:
                logger.warning(f"观影模式限速：读取下载器 {name} 失败：{error}")
                continue
            targets: List[str] = []
            for torrent in torrents:
                if torrent is None:
                    continue
                info_hash = torrent_hash(torrent, dl_type)
                if not info_hash or is_paused(torrent, dl_type):
                    continue
                targets.append(info_hash)
            if not targets:
                continue
            if self._dry_run:
                count += len(targets)
                logger.info(f"观影模式限速：试运行，本应暂停 {name} 的 {len(targets)} 个任务")
                continue
            if call_first(instance, ("pause_torrents", "stop_torrents"), targets):
                bucket = paused.setdefault(name, [])
                for info_hash in targets:
                    if info_hash not in bucket:
                        bucket.append(info_hash)
                count += len(targets)
                logger.info(f"观影模式限速：已暂停 {name} 的 {len(targets)} 个任务")
            else:
                logger.error(f"观影模式限速：暂停下载器 {name} 任务失败")
        if not self._dry_run and count:
            self.__save_paused(paused)
            stats = self.__load_stats()
            stats["paused_total"] = int(stats.get("paused_total") or 0) + count
            self.save_data(KEY_STATS, stats)
        return count

    def __resume_all(self, force: bool = False) -> int:
        """恢复本插件暂停过的任务（只恢复记录在案的 hash），返回恢复数量。"""
        paused = self.__load_paused()
        if not paused:
            return 0
        helper = DownloaderHelper()
        services = helper.get_services()
        remaining: Dict[str, List[str]] = {}
        count = 0
        for name, hashes in paused.items():
            service = services.get(name)
            instance = getattr(service, "instance", None) if service else None
            if instance is None or not hashes:
                # 下载器已被删除或没有记录，丢弃这批记录
                continue
            try:
                torrents, _error = instance.get_torrents(ids=hashes)
            except Exception:  # noqa: BLE001
                torrents = None
            live: List[str] = []
            if torrents:
                dl_type = str(getattr(service, "type", "") or "")
                live = [torrent_hash(torrent, dl_type) for torrent in torrents if torrent is not None]
                live = [item for item in live if item]
            targets = live or list(hashes)
            if self._dry_run and not force:
                count += len(targets)
                continue
            if call_first(instance, ("start_torrents", "resume_torrents"), targets):
                count += len(targets)
                logger.info(f"观影模式限速：已恢复 {name} 的 {len(targets)} 个任务")
            else:
                remaining[name] = list(hashes)
                logger.error(f"观影模式限速：恢复下载器 {name} 任务失败，保留记录待下轮重试")
        self.__save_paused(remaining)
        return count

    def __notify(self, title: str, text: str) -> None:
        """按配置发送切换通知。"""
        if not self._notify:
            return
        try:
            self.post_message(channel=None, title=f"【观影模式限速】{title}", text=text)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"观影模式限速：发送通知失败：{err}")

    def __record_switch(self, from_state: str, to_state: str, latency: Optional[float],
                        paused: int, resumed: int, dry_run: bool) -> None:
        """记录一次状态切换：事件日志 + 累计统计。"""
        events = self.__load_events()
        events.append({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "from_state": from_state,
            "to_state": to_state,
            "latency_ms": round(latency or 0.0, 2),
            "paused": paused,
            "resumed": resumed,
            "dry_run": dry_run,
        })
        self.save_data(KEY_EVENTS, events[-_MAX_EVENTS:])
        stats = self.__load_stats()
        stats["switches"] = int(stats.get("switches") or 0) + 1
        stats["last_switch"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.save_data(KEY_STATS, stats)
        state = self.__load_viewing_state()
        state["last_switch"] = stats["last_switch"]
        self.save_data(KEY_STATE, state)

    def __schedule_once_run(self, config: Dict[str, Any]) -> None:
        """勾选「立即探测一次」：延迟几秒探测一轮后自动关闭开关。"""
        try:
            from app.sdk import scheduler as scheduler_sdk

            scheduler_sdk.add_plugin_once_job(
                plugin_id=self.__class__.__name__,
                job_id=f"{self.__class__.__name__}.OnceRun",
                func=self.__once_run,
                name="观影模式立即探测",
                delay_seconds=5,
            )
        except Exception as err:  # noqa: BLE001
            logger.error(f"观影模式限速：安排立即探测失败：{err}")

    def __once_run(self) -> None:
        """执行一次性探测并把开关复位为关。"""
        try:
            summary = self.scan()
            logger.info(f"观影模式限速：立即探测完成：{summary}")
        finally:
            try:
                config = self.get_data("config") or {}
                if isinstance(config, dict):
                    config["onlyonce"] = False
                    self.update_config(config)
            except Exception:  # noqa: BLE001
                pass

    def __reset_runtime_data(self, config: Dict[str, Any]) -> None:
        """数据重置：清空切换日志与统计，保留暂停清单（避免任务卡在暂停态）。"""
        self.save_data(KEY_EVENTS, [])
        self.save_data(KEY_STATS, {})
        state = self.__load_viewing_state()
        state["confirm_on"] = 0
        state["confirm_off"] = 0
        self.save_data(KEY_STATE, state)
        logger.info("观影模式限速：已清空切换日志与统计")
        try:
            config = dict(config)
            config["reset"] = False
            self.update_config(config)
        except Exception:  # noqa: BLE001
            pass

    def __load_viewing_state(self) -> Dict[str, Any]:
        data = self.get_data(KEY_STATE)
        return dict(data) if isinstance(data, dict) else {}

    def __load_paused(self) -> Dict[str, List[str]]:
        data = self.get_data(KEY_PAUSED)
        result: Dict[str, List[str]] = {}
        if isinstance(data, dict):
            for name, hashes in data.items():
                if isinstance(hashes, list):
                    result[str(name)] = [str(item) for item in hashes if item]
        return result

    def __save_paused(self, paused: Dict[str, List[str]]) -> None:
        self.save_data(KEY_PAUSED, {name: hashes for name, hashes in paused.items() if hashes})

    def __paused_count(self) -> int:
        return sum(len(hashes) for hashes in self.__load_paused().values())

    def __load_events(self) -> List[Dict[str, Any]]:
        data = self.get_data(KEY_EVENTS)
        return list(data) if isinstance(data, list) else []

    def __load_stats(self) -> Dict[str, Any]:
        data = self.get_data(KEY_STATS)
        return dict(data) if isinstance(data, dict) else {}

    @staticmethod
    def __card(title: str, value: str, icon: str, cols: int, md: int) -> Dict[str, Any]:
        """构造仪表板卡片。"""
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "pa-3"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "text-caption text-medium-emphasis"},
                            "text": title,
                        },
                        {
                            "component": "div",
                            "props": {"class": "text-h6 d-flex align-center"},
                            "content": [
                                {"component": "VIcon",
                                 "props": {"icon": icon, "size": "small", "class": "mr-1"}},
                                {"component": "span", "text": value},
                            ],
                        },
                    ],
                }
            ],
        }

    @staticmethod
    def __bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        """把配置里的数字约束到合法区间。"""
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, number))
