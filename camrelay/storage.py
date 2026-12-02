"""本地存储管理：分段索引、TS→MP4 归档、磁盘水位清理。"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from .recorder import remux_to_mp4, probe_duration


@dataclass
class SegmentInfo:
    name: str
    path: str
    size: int
    mtime: float
    duration: float = 0.0
    archived: bool = False


class Storage:
    """管理录制目录：扫描分段、归档 MP4、按水位清理旧文件。"""

    def __init__(self, root: str, min_free_gb: float = 5.0):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.min_free_gb = min_free_gb
        self._lock = threading.Lock()
        self._index_path = self.root / ".index.json"
        self._index: dict[str, SegmentInfo] = {}
        self._load_index()

    # ------------------------------------------------------------------ #
    def _load_index(self) -> None:
        if not self._index_path.is_file():
            return
        try:
            data = json.loads(self._index_path.read_text("utf-8"))
        except Exception:
            return
        for item in data.get("segments", []):
            try:
                info = SegmentInfo(**item)
                self._index[info.name] = info
            except TypeError:
                continue

    def _save_index(self) -> None:
        tmp = self._index_path.with_suffix(".tmp")
        payload = {"segments": [asdict(v) for v in self._index.values()]}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self._index_path)

    # ------------------------------------------------------------------ #
    def scan(self) -> list[SegmentInfo]:
        """扫描目录，返回按时间倒序的分段列表（只列已封装的 mp4 与正在写的 ts）。"""
        out: list[SegmentInfo] = []
        with self._lock:
            for p in self.root.iterdir():
                if not p.is_file() or p.suffix.lower() not in (".mp4", ".ts"):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                name = p.name
                info = self._index.get(name)
                if info is None:
                    info = SegmentInfo(name=name, path=str(p), size=st.st_size,
                                       mtime=st.st_mtime,
                                       archived=p.suffix.lower() == ".mp4")
                    self._index[name] = info
                else:
                    info.size = st.st_size
                    info.mtime = st.st_mtime
                out.append(info)
        out.sort(key=lambda s: s.mtime, reverse=True)
        return out

    # ------------------------------------------------------------------ #
    def archive_segment(self, ts_path: Path, delete_source: bool = True) -> Optional[Path]:
        """把一个已关闭的 TS 分段归档成 MP4，更新索引。"""
        ts_path = Path(ts_path)
        mp4 = remux_to_mp4(ts_path, delete_source=delete_source)
        with self._lock:
            if mp4 is not None:
                dur = probe_duration(mp4)
                try:
                    st = mp4.stat()
                    self._index[mp4.name] = SegmentInfo(
                        name=mp4.name, path=str(mp4), size=st.st_size,
                        mtime=st.st_mtime, duration=dur, archived=True)
                except OSError:
                    pass
                self._index.pop(ts_path.name, None)
            self._save_index()
        return mp4

    # ------------------------------------------------------------------ #
    def disk_free_gb(self, path: Optional[str] = None) -> float:
        target = path or str(self.root)
        try:
            usage = shutil.disk_usage(target)
            return usage.free / (1024 ** 3)
        except OSError:
            return 0.0

    def enforce_watermark(self, keep_days: float = 30.0) -> list[Path]:
        """磁盘水位过低或超期时删除最旧的录像，返回被删列表。

        这里**直接扫目录**而不只看索引里的 ``archived`` 项：索引可能因崩溃、
        手工拷入、或早期版本没登记而缺失条目，若依赖它就会永远清理不掉。
        正在写入的 TS（mtime 在 30 秒内）一律跳过，避免删掉录制中的文件。
        """
        deleted: list[Path] = []
        if keep_days <= 0:
            keep_days = 1e9          # 0 表示不按时间删，只做水位保护
        segs = [s for s in self.scan() if s.path]
        segs.sort(key=lambda s: s.mtime)  # 最旧在前
        now = time.time()

        def _rm(info: SegmentInfo) -> None:
            p = Path(info.path)
            try:
                p.unlink()
                deleted.append(p)
                with self._lock:
                    self._index.pop(info.name, None)
            except OSError:
                pass

        # 1) 超期清理
        cutoff = now - keep_days * 86400
        remaining: list[SegmentInfo] = []
        for s in segs:
            if s.mtime < cutoff and (now - s.mtime) > 30:
                _rm(s)
            else:
                remaining.append(s)

        # 2) 水位清理：低于阈值时继续删，直到回到 阈值+1GB
        if self.disk_free_gb() < self.min_free_gb:
            for s in remaining:
                if self.disk_free_gb() >= self.min_free_gb + 1.0:
                    break
                if (now - s.mtime) <= 30:      # 正在写，跳过
                    continue
                _rm(s)
        if deleted:
            with self._lock:
                self._save_index()
        return deleted

    # ------------------------------------------------------------------ #
    def total_size_gb(self) -> float:
        total = 0
        for s in self.scan():
            total += s.size
        return total / (1024 ** 3)
