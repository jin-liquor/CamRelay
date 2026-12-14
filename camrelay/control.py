"""云端控制服务客户端：观看端远程触发直播 / 发送端轮询命令。

云端服务（camrelay-control/server.py）只做一件事：
    在发送端和观看端之间递话，因为发送端通常在内网，观看端连不进去。

    观看端  --POST /trigger-->  云端  <--长轮询 /poll--  发送端
    观看端  --GET  /state---->  云端  <--POST /ack-----  发送端

两套身份与 MediaMTX 一致（用户名/密码由 ServerKey 携带，见 credentials.py）：
    观看端账号 —— 只能 trigger / stop / state
    发送端账号 —— 只能 poll / ack / state
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

from .credentials import ServerCred, normalize_camcode


@dataclass
class ControlState:
    """云端回报的某路摄像头的状态。"""
    camcode: str = ""
    phase: str = ""          # requested / dispatching / starting / live / stopped / error
    cmd_id: str = ""
    duration_min: int = 0
    detail: str = ""
    since: float = 0.0
    pending: bool = False
    online: bool = False
    # 发送端当前是否在推流（由 ack 的 push 字段带回）。False + 录制中 = 仅录制。
    push: bool = False

    @property
    def is_live(self) -> bool:
        return self.phase in ("live", "starting", "dispatching")

    @property
    def push_label(self) -> str:
        """给界面显示的一句话：推流中 / 仅录制。"""
        if self.phase not in ("live", "starting", "dispatching"):
            return ""
        return "推流中" if self.push else "仅录制"

    def describe(self) -> str:
        m = {
            "requested": "已请求开播，等待摄像头响应…",
            "dispatching": "摄像头已接单，正在启动…",
            "starting": "摄像头正在采集…",
            "live": "直播中",
            "stopping": "正在停止…",
            "stopped": "已停止",
            "error": "出错",
        }.get(self.phase, self.phase or "未知")
        if self.detail and self.phase in ("error", "live"):
            m += f"（{self.detail}）"
        elif self.phase == "live":
            # 发送端没给 detail 时，至少把推流状态说清楚（推流中 / 仅录制）
            label = self.push_label
            if label:
                m += f"（{label}）"
        return m


class ControlClient:
    """封装 HTTP 调用；所有方法都失败返回 None/False，不抛异常。"""

    def __init__(self, cred: ServerCred, timeout: float = 15.0,
                 ssl_context=None):
        self.cred = cred
        self.timeout = timeout
        self.ssl_context = ssl_context
        self.base = cred.control_base()

    # ------------------------------------------------------------------ #
    @staticmethod
    def _cam(camcode: str) -> str:
        """CamCode 一律归一化后再上云。

        观看端界面上显示的 CamCode 带横线（5VFY-4ZCR），发送端注册的是
        归一化后的 5VFY42CR。若不统一，云端会当成两个摄像头，
        命令投进一个没人监听的槽位，表现就是「远程唤醒没反应」。
        """
        return normalize_camcode(camcode or "")

    def _req(self, path: str, *, role: str, data: Optional[dict] = None,
             timeout: Optional[float] = None, retries: int = 3) -> Optional[dict]:
        url = self.base + path
        body = None
        headers = {"Accept": "application/json", "Connection": "close"}
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        user, pw = (self.cred.view_user, self.cred.view_pw) if role == "view" \
            else (self.cred.pub_user, self.cred.pub_pw)
        tok = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {tok}"
        req = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST" if data is not None else "GET")
        # 偶尔会有 SYN 丢失导致首个连接干等十几秒才建起来。
        # 这里对「连不上」重试，对 HTTP 4xx/5xx 这种明确答复不重试。
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout,
                                            context=self.ssl_context) as r:
                    raw = r.read()
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError:
                return None                     # 云端明确拒绝（401/403/404…）
            except (urllib.error.URLError, OSError):
                if attempt >= retries:
                    return None
                time.sleep(0.5 * (attempt + 1))
            except json.JSONDecodeError:
                return None
        return None

    # --- 观看端 -------------------------------------------------------- #
    def trigger(self, camcode: str, duration_min: int = 30,
                push: bool = True) -> Optional[dict]:
        return self._req("/api/v1/trigger", role="view",
                         data={"camcode": self._cam(camcode),
                               "duration_min": duration_min,
                               "push": push})

    def stop_remote(self, camcode: str, stop_record: bool = True,
                    stop_push: bool = True) -> Optional[dict]:
        """请求远端停止。

        * ``stop_push=True, stop_record=False`` —— 只关推流，录制继续；
        * ``stop_record=True`` —— 全停（推流随之停止）；
        * 两参数都有默认值，旧调用 ``stop_remote(code)`` 语义不变（全停）。
        """
        return self._req("/api/v1/stop", role="view",
                         data={"camcode": self._cam(camcode),
                               "stop_record": bool(stop_record),
                               "stop_push": bool(stop_push)})

    # --- 发送端 -------------------------------------------------------- #
    def poll(self, camcode: str, wait: float = 20.0) -> Optional[dict]:
        # 长轮询要留出比 wait 更长的超时，否则云端还没回就先断
        return self._req(
            f"/api/v1/poll?camcode={self._cam(camcode)}&wait={wait:.0f}",
            role="pub", timeout=wait + 12.0, retries=0)

    def ack(self, camcode: str, stage: str, detail: str = "",
            cmd_id: str = "", push: bool | None = None) -> Optional[dict]:
        """回报状态。``push`` 带上发送端当前是否在推流，供观看端显示
        「推流中 / 仅录制」；None 表示本次不改变云端记录的值。"""
        data = {"camcode": self._cam(camcode), "stage": stage,
                "detail": detail, "cmd_id": cmd_id}
        if push is not None:
            data["push"] = bool(push)
        return self._req("/api/v1/ack", role="pub", data=data)

    # --- 双方 ---------------------------------------------------------- #
    def state(self, camcode: str) -> Optional[ControlState]:
        cam = self._cam(camcode)
        r = self._req(f"/api/v1/state?camcode={cam}", role="view")
        if r is None:
            r = self._req(f"/api/v1/state?camcode={cam}", role="pub")
        if not r:
            return None
        st = r.get("state") or {}
        return ControlState(
            camcode=r.get("camcode", camcode),
            phase=str(st.get("phase") or ""),
            cmd_id=str(st.get("cmd_id") or ""),
            duration_min=int(st.get("duration_min") or 0),
            detail=str(st.get("detail") or ""),
            since=float(st.get("since") or 0),
            pending=bool(r.get("pending")),
            push=bool(st.get("push")),
        )

    def reachable(self) -> bool:
        """云端 8443 是否可达（安全组没放行时会 False）。"""
        r = self._req("/healthz", role="view", timeout=6.0)
        return bool(r and r.get("ok"))


class TriggerWatcher:
    """发送端后台线程：长轮询云端命令，收到就回调。

    回调发生在后台线程，GUI 侧必须自己切回主线程。
    """

    def __init__(self, cred: ServerCred, camcode: str,
                 on_command: Callable[[dict], None],
                 on_error: Optional[Callable[[str], None]] = None,
                 interval_s: float = 2.0):
        self.cred = cred
        self.camcode = camcode
        self.on_command = on_command
        self.on_error = on_error or (lambda s: None)
        self.interval_s = interval_s
        # 身份指纹：CamCode 没变但更换了 ServerKey（同 host 不同账号）时必须重建
        self.identity = (cred.host, cred.ctrl_port, cred.pub_user, cred.pub_pw)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._client = ControlClient(cred, timeout=8.0)
        self._fail = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="TriggerWatcher")
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """停止轮询。

        长轮询被切成 ``_CHUNK`` 秒一片（见 ``_loop``），所以这里最多
        等一片的时间；等太久会拖慢关闭窗口。若线程还活着也不能把它
        丢下 —— 它会继续 poll 同一条 camcode 把下一条命令"抢走"。
        """
        self._stop.set()
        th = self._thread
        if th:
            th.join(timeout=timeout)
            if th.is_alive():
                # 极端情况（DNS/网络卡死）：保留引用，等它自己退出
                self.on_error("停止轮询超时，旧连接将在后台自行结束")
            else:
                self._thread = None

    # 长轮询分片：云端最多压着这么久不回。取 4 秒是为了「点关闭立刻退出」
    # —— 一片回来就能看到 _stop，不必等满 20 秒。
    _CHUNK = 4.0

    def _loop(self) -> None:
        while not self._stop.is_set():
            r = None
            try:
                # 一片没命令就接着要下一片，攒满一拍才判重连/退避
                while not self._stop.is_set():
                    r = self._client.poll(self.camcode, wait=self._CHUNK)
                    if r is None or r.get("cmd"):
                        break
            except Exception as exc:          # noqa: BLE001
                r = None
                self.on_error(f"轮询异常：{exc}")
            if self._stop.is_set():
                break
            if r is None:
                # 云端不可达：退避，别把日志刷爆
                self._fail = min(self._fail + 1, 6)
                self.on_error("云端控制服务不可达")
                self._stop.wait(self.interval_s * self._fail)
                continue
            self._fail = 0
            cmd = r.get("cmd")
            if cmd:
                try:
                    self.on_command(cmd)
                except Exception as exc:      # noqa: BLE001
                    self.on_error(f"处理命令失败：{exc}")
