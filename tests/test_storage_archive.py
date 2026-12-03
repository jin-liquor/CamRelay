"""归档三态语义测试：空片段清理、真失败带原因、失败达到上限后停止重试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from camrelay import recorder
from camrelay.storage import MAX_ARCHIVE_ATTEMPTS, Storage


def _write_ts(path: Path, size: int, fill: bytes = b"\x00") -> Path:
    path.write_bytes(fill * size)
    return path


def test_empty_ts_is_cleaned_and_reported_skipped(tmp_path):
    ts = _write_ts(tmp_path / "cam_20261203_114133.ts", 0)
    st = Storage(str(tmp_path))

    result = st.archive_segment(ts)

    assert result.status == "skipped"
    assert result.mp4 is None
    assert not ts.exists(), "0 字节 TS 应被清理，不能留在目录里反复触发归档"
    assert "清理" in result.reason
    assert result.attempts == 0
    # 索引里不能留下待归档记录
    assert ts.name not in st._index


def test_empty_ts_that_cannot_be_deleted_is_skipped_not_failed(tmp_path):
    ts = _write_ts(tmp_path / "cam_locked.ts", 0)
    st = Storage(str(tmp_path))

    # Windows 上保持句柄打开即可阻止 unlink，模拟「文件被占用」
    with ts.open("rb"):
        result = st.archive_segment(ts)

    assert result.status == "skipped"
    assert "删除失败" in result.reason


def test_truncated_ts_fails_with_reason_and_gives_up_after_limit(tmp_path):
    ts = _write_ts(tmp_path / "cam_broken.ts", 4096, fill=b"\x47garbage")
    st = Storage(str(tmp_path))

    first = st.archive_segment(ts)
    assert first.status == "failed"
    assert first.reason, "真失败必须带回 ffmpeg 的原因，不能只有文件名"
    assert first.attempts == 1 and not first.final

    second = st.archive_segment(ts)
    assert second.status == "failed" and second.attempts == 2 and not second.final

    third = st.archive_segment(ts)
    assert third.status == "failed"
    assert third.attempts == MAX_ARCHIVE_ATTEMPTS
    assert third.final, "达到上限后必须标记为最终失败，调用方不再排队"

    # 失败次数要落盘，重启后不会再从 1 开始无限重试
    reloaded = Storage(str(tmp_path))
    assert reloaded._index[ts.name].attempts == MAX_ARCHIVE_ATTEMPTS


def test_missing_source_is_skipped(tmp_path):
    st = Storage(str(tmp_path))
    result = st.archive_segment(tmp_path / "cam_gone.ts")
    assert result.status == "skipped"
    assert "不存在" in result.reason


def test_existing_mp4_is_reused_as_success(tmp_path):
    ts = _write_ts(tmp_path / "cam_ok.ts", 4096)
    mp4 = tmp_path / "cam_ok.mp4"
    mp4.write_bytes(b"\x00" * 4096)
    st = Storage(str(tmp_path))

    result = st.archive_segment(ts)

    assert result.status == "ok"
    assert result.mp4 == mp4
    assert not ts.exists(), "已归档成功时源 TS 应被删除"
    assert st._index[mp4.name].archived is True


def test_remux_result_reports_last_ffmpeg_line(tmp_path):
    """坏文件的重封装失败必须把 ffmpeg 的错误行带出来。"""
    ts = _write_ts(tmp_path / "cam_broken2.ts", 4096, fill=b"\x00")
    result = recorder.remux_to_mp4(ts)
    assert result.status == "failed"
    assert result.reason.startswith("ffmpeg 退出码") or "未生成有效 MP4" in result.reason
    assert not (tmp_path / "cam_broken2.mp4").exists(), "失败时不能留下半成品 MP4"


def test_zero_byte_cleanup_does_not_touch_other_recordings(tmp_path):
    empty = _write_ts(tmp_path / "cam_empty.ts", 0)
    keep = _write_ts(tmp_path / "cam_keep.ts", 8192)
    st = Storage(str(tmp_path))

    st.archive_segment(empty)

    assert not empty.exists()
    assert keep.exists(), "清理空片段绝不允许连带删掉正常录像"
