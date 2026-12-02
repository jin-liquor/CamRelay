"""调度器边界条件单元测试（无需 GUI）。"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from camrelay.scheduler import (ScheduleRule, TimeWindow, ScheduleConfig,
                                load_schedule, save_schedule)

ok = 0
fail = 0

def check(name, got, want):
    global ok, fail
    if got == want:
        ok += 1
        print(f"  PASS  {name}")
    else:
        fail += 1
        print(f"  FAIL  {name}: got={got} want={want}")

def at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm)

print("[1] 工作日 09:00-18:00（2026-12-02 是周三）")
r = ScheduleRule(weekdays=[0, 1, 2, 3, 4], windows=[TimeWindow("09:00", "18:00")])
check("周三 10:00 命中", r.active_at(at(2026, 12, 2, 10, 0)), True)
check("周三 08:59 不命中", r.active_at(at(2026, 12, 2, 8, 59)), False)
check("周三 18:00 不命中(右开)", r.active_at(at(2026, 12, 2, 18, 0)), False)
check("周六 10:00 不命中", r.active_at(at(2026, 12, 5, 10, 0)), False)

print("[2] 跨零点 22:00-02:00")
r2 = ScheduleRule(weekdays=None, windows=[TimeWindow("22:00", "02:00")])
check("23:30 命中", r2.active_at(at(2026, 12, 2, 23, 30)), True)
check("01:30 命中", r2.active_at(at(2026, 12, 2, 1, 30)), True)
check("12:00 不命中", r2.active_at(at(2026, 12, 2, 12, 0)), False)

print("[3] 指定日期优先于星期")
r3 = ScheduleRule(weekdays=[0], dates=["2026-12-25"], windows=[TimeWindow("00:00", "23:59")])
check("2026-12-25(周五) 命中", r3.active_at(at(2026, 12, 25, 12, 0)), True)
check("2026-12-21(周一) 不命中", r3.active_at(at(2026, 12, 21, 12, 0)), False)

print("[4] 禁用规则永不命中")
r4 = ScheduleRule(enabled=False, weekdays=None, windows=[TimeWindow("00:00", "23:59")])
check("禁用不命中", r4.active_at(at(2026, 12, 2, 12, 0)), False)

print("[5] 多时段 + describe")
r5 = ScheduleRule(weekdays=[5, 6],
                  windows=[TimeWindow("08:00", "12:00"), TimeWindow("14:00", "18:00")])
check("周六 09:00", r5.active_at(at(2026, 12, 5, 9, 0)), True)
check("周六 13:00", r5.active_at(at(2026, 12, 5, 13, 0)), False)
print("    describe:", r5.describe())

print("[6] ScheduleConfig 多规则与 keep_days")
cfg = ScheduleConfig(rules=[r, r3], keep_days=3.0)
check("keep_days", cfg.keep_days, 3.0)
rec, push, desc = cfg.should_record_at(at(2026, 12, 25, 12, 0))
check("12-25 命中(规则2)", rec, True)

print("[7] JSON 往返")
p = Path("E:/workspace/CamRelay/_sched_roundtrip.json")
save_schedule(p, cfg)
cfg2 = load_schedule(p)
check("规则数", len(cfg2.rules), 2)
check("keep_days 保持", cfg2.keep_days, 3.0)
check("往返后判定一致", cfg2.should_record_at(at(2026, 12, 5, 9, 0))[0],
      cfg.should_record_at(at(2026, 12, 5, 9, 0))[0])
p.unlink()

print(f"\n=== {ok} passed, {fail} failed ===")
sys.exit(0 if fail == 0 else 1)