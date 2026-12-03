"""凭证与配置：ServerKey 编解码 + Windows DPAPI 本地加密存储。

设计要点
--------
* **ServerKey** 是一串自带全部连接信息的凭证：解出来就是服务器地址、各协议端口、
  发布/读取口令。用户只需粘贴一次，之后本机用 DPAPI 加密保存，不再明文落盘。
* **CamCode** 是摄像头的短编码（形如 ``K7M2-9QXA``），映射到云端 path ``live/k7m29qxa``。
* DPAPI 用当前 Windows 用户的密钥加密，拷到别的机器/别的用户下解不开 —— 这是
  "本地保存密码" 的正确做法，比自建 AES 密钥更安全（密钥由系统托管）。
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import secrets
import string
import zlib
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

KEY_PREFIX = "CR1-"

# CamCode 字符集：去掉容易看错的 0/O/1/I/L
CAMCODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CAMCODE_LEN = 8


# --------------------------------------------------------------------------- #
# ServerKey 编解码
# --------------------------------------------------------------------------- #
@dataclass
class ServerCred:
    """从 ServerKey 解出的服务器连接信息。

    注意这里有两套完全不同的凭证，**不能混用**：

    * ``pub_user`` / ``pub_pw``、``view_user`` / ``view_pw`` —— MediaMTX 的 HTTP 级
      账号密码，写在 SRT streamid 里（``streamid=publish:path:user:pass``）或
      RTSP/HLS 的 Basic Auth 里。
    * ``srt_pub_pass`` / ``srt_read_pass`` —— MediaMTX 的 ``srtPublishPassphrase`` /
      ``srtReadPassphrase``，是 SRT 协议层的 AES 加密口令（``passphrase=`` 参数）。

    曾经把 ``read_pass`` 同时当账号密码和加密口令用过，结果 SRT 连接直接被拒。
    """

    host: str
    srt_port: int = 8890
    rtsp_port: int = 8554
    rtmp_port: int = 1935
    hls_port: int = 8888
    ctrl_port: int = 8443
    pub_user: str = "pub"
    pub_pw: str = ""
    view_user: str = "view"
    view_pw: str = ""
    srt_pub_pass: str = ""
    srt_read_pass: str = ""
    name: str = ""
    control_https: bool = False

    # --- 便捷 URL 构造 --------------------------------------------------- #
    def control_base(self) -> str:
        """云端控制服务地址；旧 ServerKey 缺少标志时仍使用 HTTP。"""
        scheme = "https" if self.control_https else "http"
        return f"{scheme}://{self.host}:{self.ctrl_port}"

    def srt_publish_url(self, camcode: str, latency_ms: int = 200) -> str:
        path = camcode_to_path(camcode)
        sid = f"publish:live/{path}:{self.pub_user}:{self.pub_pw}"
        q = ["mode=caller", f"streamid={sid}", "pkt_size=1316",
             f"latency={latency_ms}"]
        if self.srt_pub_pass:
            q += [f"passphrase={self.srt_pub_pass}", "pbkeylen=32"]
        return f"srt://{self.host}:{self.srt_port}?{'&'.join(q)}"

    def srt_read_url(self, camcode: str, latency_ms: int = 200) -> str:
        path = camcode_to_path(camcode)
        sid = f"read:live/{path}:{self.view_user}:{self.view_pw}"
        q = ["mode=caller", f"streamid={sid}", "pkt_size=1316",
             f"latency={latency_ms}", "timeout=8000000"]
        if self.srt_read_pass:
            q += [f"passphrase={self.srt_read_pass}", "pbkeylen=32"]
        return f"srt://{self.host}:{self.srt_port}?{'&'.join(q)}"

    def rtsp_url(self, camcode: str) -> str:
        path = camcode_to_path(camcode)
        if self.view_pw:
            return f"rtsp://{self.view_user}:{self.view_pw}@{self.host}:{self.rtsp_port}/live/{path}"
        return f"rtsp://{self.host}:{self.rtsp_port}/live/{path}"

    def hls_url(self, camcode: str) -> str:
        return f"http://{self.host}:{self.hls_port}/live/{camcode_to_path(camcode)}/index.m3u8"


def encode_server_key(cred: ServerCred) -> str:
    """把 ServerCred 压成 ``CR1-XXXX...`` 形式的字符串。"""
    payload = {
        "v": 1,
        "h": cred.host,
        "s": cred.srt_port,
        "r": cred.rtsp_port,
        "t": cred.rtmp_port,
        "l": cred.hls_port,
        "c": cred.ctrl_port,
        # 账号密码（MediaMTX auth）
        "u": cred.pub_user,
        "p": cred.pub_pw,
        "w": cred.view_user,
        "q": cred.view_pw,
        # SRT 协议层加密口令
        "a": cred.srt_pub_pass,
        "b": cred.srt_read_pass,
        "n": cred.name,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    packed = zlib.compress(raw, 9)
    body = base64.b32encode(packed).decode("ascii").rstrip("=")
    # 每 8 字符插一个 '-'，方便人工抄写/核对
    chunks = [body[i:i + 8] for i in range(0, len(body), 8)]
    return KEY_PREFIX + "-".join(chunks)


def decode_server_key(key: str) -> ServerCred:
    """解析 ServerKey；格式不对时抛 ValueError（带可读原因）。"""
    s = "".join(key.split())  # 去掉所有空白
    if not s.upper().startswith(KEY_PREFIX):
        raise ValueError(f"ServerKey 应以 {KEY_PREFIX} 开头")
    body = s[len(KEY_PREFIX):].replace("-", "").upper()
    if not body:
        raise ValueError("ServerKey 内容为空")
    pad = (-len(body)) % 8
    try:
        packed = base64.b32decode(body + "=" * pad)
    except Exception as exc:
        raise ValueError(f"ServerKey 编码损坏：{exc}") from exc
    try:
        payload = json.loads(zlib.decompress(packed).decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"ServerKey 内容损坏：{exc}") from exc
    if not isinstance(payload, dict) or "h" not in payload:
        raise ValueError("ServerKey 缺少服务器地址")
    return ServerCred(
        host=payload["h"],
        srt_port=int(payload.get("s", 8890)),
        rtsp_port=int(payload.get("r", 8554)),
        rtmp_port=int(payload.get("t", 1935)),
        hls_port=int(payload.get("l", 8888)),
        ctrl_port=int(payload.get("c", 8443)),
        pub_user=payload.get("u", "pub"),
        pub_pw=payload.get("p", ""),
        view_user=payload.get("w", "view"),
        view_pw=payload.get("q", ""),
        srt_pub_pass=payload.get("a", ""),
        srt_read_pass=payload.get("b", ""),
        name=payload.get("n", ""),
    )


# --------------------------------------------------------------------------- #
# CamCode
# --------------------------------------------------------------------------- #
def new_camcode() -> str:
    """生成一个随机 CamCode，形如 ``K7M2-9QXA``。"""
    raw = "".join(secrets.choice(CAMCODE_ALPHABET) for _ in range(CAMCODE_LEN))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_camcode(code: str) -> str:
    """去掉分隔符并转大写，容忍用户输错分隔符。"""
    cleaned = "".join(ch for ch in code.upper() if ch.isalnum())
    return cleaned


def camcode_to_path(code: str) -> str:
    """CamCode -> 云端 path 名（小写无分隔）。"""
    norm = normalize_camcode(code)
    if not norm:
        raise ValueError("CamCode 不能为空")
    return norm.lower()


def is_valid_camcode(code: str) -> bool:
    norm = normalize_camcode(code)
    if len(norm) != CAMCODE_LEN:
        return False
    return all(ch in CAMCODE_ALPHABET for ch in norm)


# --------------------------------------------------------------------------- #
# Windows DPAPI
# --------------------------------------------------------------------------- #
class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob_from_bytes(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def dpapi_encrypt(plaintext: bytes, entropy: bytes = b"CamRelay.v1") -> bytes:
    """用当前 Windows 用户的 DPAPI 密钥加密。"""
    if os.name != "nt":
        raise OSError("DPAPI 仅在 Windows 上可用")
    in_blob, _buf = _blob_from_bytes(plaintext)
    ent_blob, _ent = _blob_from_bytes(entropy)
    out_blob = _DataBlob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob), None, ctypes.byref(ent_blob),
        None, None, 0, ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptProtectData 失败，错误码 {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def dpapi_decrypt(ciphertext: bytes, entropy: bytes = b"CamRelay.v1") -> bytes:
    """DPAPI 解密；换用户/换机器会失败。"""
    if os.name != "nt":
        raise OSError("DPAPI 仅在 Windows 上可用")
    in_blob, _buf = _blob_from_bytes(ciphertext)
    ent_blob, _ent = _blob_from_bytes(entropy)
    out_blob = _DataBlob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, ctypes.byref(ent_blob),
        None, None, 0, ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData 失败，错误码 {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


# --------------------------------------------------------------------------- #
# 配置持久化
# --------------------------------------------------------------------------- #
def _ensure_dir(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False


def config_dir() -> Path:
    """挑一个可写的配置目录。

    现实中 APPDATA 可能被组策略/安全软件锁住（实测报
    `PermissionError: [WinError 5] 拒绝访问`），这种情况下绝不能让它把
    启动整个打断——用户看到的是「启动失败」弹窗，程序直接起不来。
    依次退到 LOCALAPPDATA、用户主目录，全都不行就用最后一个候选路径，
    后续读写失败再由 load_config / save_config 自己的兜底处理。
    """
    candidates: list[Path] = []
    for env in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "CamRelay")
    candidates.append(Path.home() / "CamRelay")
    for d in candidates:
        if _ensure_dir(d):
            return d
    return candidates[-1]


@dataclass
class AppConfig:
    """本地配置。敏感字段以 ServerKey 形式整体加密保存。"""

    server_key: str = ""
    camcode: str = ""
    control_https: bool = False
    record_dir: str = ""
    last_mode: str = "send"
    # 录制参数
    record_crf: int = 23
    record_preset: str = "veryfast"
    record_segment_minutes: int = 60
    disk_min_free_gb: float = 5.0
    # 上传码率（kbps）—— 决定云端流量，与本地录像画质完全独立
    push_bitrate_k: int = 900
    # 接收端预览分辨率上限
    preview_w: int = 960
    preview_h: int = 540
    # 远程唤醒 / 单场直播上限
    remote_wake: bool = True
    live_limit_min: int = 30
    live_auto_stop: bool = True
    tray_minimize: bool = True      # 点关闭按钮时隐藏到托盘（继续录制）
    extra: dict[str, Any] = field(default_factory=dict)

    # --- 派生 ------------------------------------------------------------ #
    def cred(self) -> ServerCred | None:
        if not self.server_key:
            return None
        try:
            cred = decode_server_key(self.server_key)
            cred.control_https = self.control_https
            return cred
        except ValueError:
            return None


def _config_path() -> Path:
    return config_dir() / "config.dat"


def save_config(cfg: AppConfig) -> None:
    """加密写入配置文件（整体 DPAPI 加密）。"""
    data = json.dumps(asdict(cfg), ensure_ascii=False).encode("utf-8")
    blob = dpapi_encrypt(data)
    try:
        path = _config_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, path)
    except OSError:
        # 配置目录不可写（只读安装位置 / 被安全软件拦住）时静默失败，
        # 程序继续以当前内存里的设置运行，下次启动回到默认值。
        pass


def _default_record_dir() -> str:
    return str(Path.home() / "CamRelay" / "recordings")


def load_config() -> AppConfig:
    """读取配置；文件不存在或解不开都返回默认配置。

    注意：默认配置里 server_key / camcode 一律为空——发布版不预置任何
    服务器信息，必须由用户自己粘贴 ServerKey。录像目录则要给个能直接用的
    默认值，否则首次启动点「开始录制」会因空路径失败。
    """
    cfg = _load_config_raw()
    if not cfg.record_dir:
        cfg.record_dir = _default_record_dir()
    return cfg


def _load_config_raw() -> AppConfig:
    path = _config_path()
    if not path.is_file():
        return AppConfig()
    try:
        raw = dpapi_decrypt(path.read_bytes())
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return AppConfig()
    known = {f for f in AppConfig.__dataclass_fields__}  # type: ignore[attr-defined]
    kwargs = {k: v for k, v in payload.items() if k in known}
    return AppConfig(**kwargs)
