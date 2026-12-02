"""定时调度：按星期 / 日期 / 时段自动开启和停止录制与直播。

支持三种触发方式并存：

* **手动**：点按钮立刻开始/停止。
* **日程（schedule）**：勾选星期几 + 起止时间，例如"周一到周五 09:00-18:00"。
* **指定日期**：一次性任务，如"2026-12-25 20:00-22:00"。

判定逻辑每 20 秒跑一次，算出「此刻是否应该录像」。状态机只在 应该/不应该
发生变化时动作，所以不会重复启动。跨零点时段（22:00-02:00）也支持。
"""
from __future__ import annotations

import datetime as _dt
import json
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Optional

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


@dataclass
class TimeWindow:
    """一天之内的一个时段。start/end 为 "HH:MM"。"""

    start: str = "09:00"
    end: str = "18:00"

    def minutes_range(self) -> tuple[int, int]:
        sh, sm = (int(x) for x in self.start.split(":"))
        eh, em = (int(x) for x in self.end.split(":"))
        return sh * 60 + sm, eh * 60 + em

    def contains(self, when: _dt.datetime) -> bool:
        cur = when.hour * 60 + when.minute
        a, b = self.minutes_range()
        if a == b:
            return False
        if a < b:
            return a <= cur < b
        # 跨零点，例如 22:00-02:00
        return cur >= a or cur < b


@dataclass
class ScheduleRule:
    """一条定时规则。"""

    enabled: bool = True
    weekdays: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])  # 0=周一
    windows: list[TimeWindow] = field(default_factory=lambda: [TimeWindow()])
    # 指定日期（YYYY-MM-DD）；为空表示按星期循环
    dates: list[str] = field(default_factory=list)
    # 该规则生效期间是否推流（直播）；False 表示只录不推
    push: bool = True
    label: str = ""

    # ------------------------------------------------------------------ #
    def active_at(self, when: _dt.datetime) -> bool:
        if not self.enabled:
            return False
        # 日期白名单优先
        if self.dates:
            ds = when.strftime("%Y-%m-%d")
            if ds not in self.dates:
                return False
        else:
            # 星期全不勾 = 每天都算（避免 None/空列表直接崩掉）
            wd = self.weekdays if self.weekdays else list(range(7))
            if when.weekday() not in wd:
                return False
        return any(w.contains(when) for w in self.windows)

    def describe(self) -> str:
        wd = self.weekdays if self.weekdays else list(range(7))
        if self.dates:
            days = "、".join(self.dates)
        elif sorted(wd) == [0, 1, 2, 3, 4]:
            days = "工作日"
        elif sorted(wd) == [5, 6]:
            days = "周末"
        elif sorted(wd) == list(range(7)):
            days = "每天"
        else:
            days = "、".join(WEEKDAY_NAMES[d] for d in sorted(wd))
        times = "、".join(f"{w.start}-{w.end}" for w in self.windows)
        return f"{self.label or days}  {times}" + ("" if self.push else "（仅录制）")


@dataclass
class ScheduleConfig:
    rules: list[ScheduleRule] = field(default_factory=list)
    # 录像保留天数；0 表示不自动删
    keep_days: float = 3.0
    # 磁盘剩余低于此值(GB)时无条件清理最旧的
    min_free_gb: float = 5.0

    def to_json(self) -> str:
        return json.dumps(
            {"rules": [asdict(r) for r in self.rules],
             "keep_days": self.keep_days,
             "min_free_gb": self.min_free_gb},
            ensure_ascii=False, indent=1)

    @classmethod
    def from_json(cls, text: str) -> "ScheduleConfig":
        try:
            d = json.loads(text)
        except Exception:
            return cls()
        rules = []
        for rd in d.get("rules", []):
            try:
                wins = [TimeWindow(**w) for w in rd.get("windows", [])] or [TimeWindow()]
                rules.append(ScheduleRule(
                    enabled=bool(rd.get("enabled", True)),
                    weekdays=[int(x) for x in rd.get("weekdays", [0, 1, 2, 3, 4])],
                    windows=wins,
                    dates=[str(x) for x in rd.get("dates", [])],
                    push=bool(rd.get("push", True)),
                    label=str(rd.get("label", "")),
                ))
            except Exception:
                continue
        return cls(rules=rules,
                   keep_days=float(d.get("keep_days", 3.0)),
                   min_free_gb=float(d.get("min_free_gb", 5.0)))

    def should_record_at(self, when: _dt.datetime) -> tuple[bool, bool, str]:
        """返回 (是否应录制, 是否应推流, 命中的规则描述)。"""
        for r in self.rules:
            if r.active_at(when):
                return True, r.push, r.describe()
        return False, False, ""


class Scheduler:
    """后台轮询调度器：状态变化时回调 on_change(should_record, should_push, desc)。"""

    def __init__(self, config: ScheduleConfig,
                 on_change: Callable[[bool, bool, str], None],
                 interval_s: float = 20.0):
        self.config = config
        self.on_change = on_change
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last: Optional[bool] = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                       name="Scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                pass
            if self._stop.wait(self.interval_s):
                break

    def _tick(self) -> None:
        rec, push, desc = self.config.should_record_at(_dt.datetime.now())
        if rec != self._last:
            self._last = rec
            self.on_change(rec, push, desc)

    # 立刻重新判定（用户改规则后调用，不用等下一个周期）
    def poke(self) -> None:
        self._last = None
        try:
            self._tick()
        except Exception:
            pass


def load_schedule(path: Path) -> ScheduleConfig:
    if not path.is_file():
        return ScheduleConfig()
    try:
        return ScheduleConfig.from_json(path.read_text("utf-8"))
    except Exception:
        return ScheduleConfig()


def save_schedule(path: Path, cfg: ScheduleConfig) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(cfg.to_json(), "utf-8")
    import os
    os.replace(tmp, path)
