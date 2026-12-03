"""Schedule boundary and scheduler state-transition tests."""
from datetime import datetime

from camrelay.scheduler import (
    ScheduleConfig,
    ScheduleRule,
    Scheduler,
    TimeWindow,
    load_schedule,
    save_schedule,
)


def at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm)


def test_weekday_window_and_right_open_end():
    rule = ScheduleRule(weekdays=[0, 1, 2, 3, 4],
                        windows=[TimeWindow("09:00", "18:00")])
    assert rule.active_at(at(2026, 12, 2, 10, 0))
    assert not rule.active_at(at(2026, 12, 2, 8, 59))
    assert not rule.active_at(at(2026, 12, 2, 18, 0))
    assert not rule.active_at(at(2026, 12, 5, 10, 0))


def test_cross_midnight_uses_start_weekday_and_open_end():
    monday = ScheduleRule(weekdays=[0], windows=[TimeWindow("22:00", "02:00")])
    assert monday.active_at(at(2026, 12, 7, 22, 0))  # Monday start inclusive
    assert monday.active_at(at(2026, 12, 8, 1, 0))   # Tuesday after midnight, Monday rule
    assert not monday.active_at(at(2026, 12, 8, 2, 0))
    assert not monday.active_at(at(2026, 12, 8, 12, 0))


def test_sunday_crosses_week_boundary():
    sunday = ScheduleRule(weekdays=[6], windows=[TimeWindow("23:00", "02:00")])
    assert sunday.active_at(at(2026, 12, 6, 23, 30))
    assert at(2026, 12, 7, 1, 0).weekday() == 0
    assert sunday.active_at(at(2026, 12, 7, 1, 0))


def test_date_allowlist_uses_window_start_date():
    rule = ScheduleRule(dates=["2026-12-07"],
                        windows=[TimeWindow("22:00", "02:00")])
    assert rule.active_at(at(2026, 12, 8, 1, 0))
    assert not rule.active_at(at(2026, 12, 8, 2, 0))
    assert not rule.active_at(at(2026, 12, 8, 23, 0))


def test_equal_start_and_end_is_empty():
    rule = ScheduleRule(weekdays=list(range(7)),
                        windows=[TimeWindow("22:00", "22:00")])
    assert not rule.active_at(at(2026, 12, 7, 22, 0))
    assert not rule.active_at(at(2026, 12, 8, 1, 0))


def test_scheduler_notifies_push_changes_once(monkeypatch):
    results = iter([
        (True, True, "record+push"),
        (True, False, "record only"),
        (True, False, "renamed description"),
        (True, True, "record+push"),
        (False, False, "inactive"),
    ])
    config = ScheduleConfig()
    monkeypatch.setattr(config, "should_record_at", lambda _now: next(results))
    calls = []
    scheduler = Scheduler(config, lambda *args: calls.append(args))

    for _ in range(5):
        scheduler._tick()

    assert calls == [
        (True, True, "record+push"),
        (True, False, "record only"),
        (True, True, "record+push"),
        (False, False, "inactive"),
    ]


def test_config_json_roundtrip_uses_isolated_tmp_path(tmp_path):
    rule = ScheduleRule(weekdays=[0, 1], windows=[TimeWindow("08:00", "10:00")])
    config = ScheduleConfig(rules=[rule], keep_days=3.0)
    path = tmp_path / "schedule.json"

    save_schedule(path, config)
    loaded = load_schedule(path)

    assert len(loaded.rules) == 1
    assert loaded.keep_days == 3.0
    assert loaded.should_record_at(at(2026, 12, 7, 9, 0)) == \
        config.should_record_at(at(2026, 12, 7, 9, 0))
