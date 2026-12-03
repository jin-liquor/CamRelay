"""RoomView construction and room-stream recording integration tests."""
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt5.QtWidgets import QApplication

from camrelay import room_view
from camrelay.ffmpeg_util import ffprobe
from camrelay.room_view import RoomView


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication(sys.argv[:1])


@pytest.fixture
def app(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        extra={}, camcode="", record_dir=str(tmp_path),
        cred=lambda: None,
    )
    monkeypatch.setattr(room_view, "save_config", lambda _cfg: None)
    return SimpleNamespace(cfg=cfg)


class DummyPlayer:
    def __init__(self, **_kwargs):
        pass

    def set_audio_enabled(self, _enabled):
        pass

    def stop(self):
        pass


def test_room_view_constructs_and_record_slots_exist(qapp, app):
    view = RoomView(app)
    assert callable(view._sync_room_recording)
    assert callable(view._update_room_record_status)
    assert view.chk_room_record.isChecked()
    view.stop()
    view.deleteLater()


def test_room_view_records_remote_audio_video_stream_and_cleans_up(
        qapp, app, monkeypatch, tmp_path):
    monkeypatch.setattr(room_view, "Player", DummyPlayer)
    source = tmp_path / "source.ts"
    subprocess.run([
        room_view.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", "3", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts", str(source),
    ], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    view = RoomView(app)
    view._client = SimpleNamespace(member_token="test-token", clear_token=lambda: None)
    view._self_member_id = "self"
    view.lb_code.setText("ABC123")
    view._sync_players = lambda: None
    view._apply_members([
        {"member_id": "self", "name": "本机", "read_url": str(source), "online": True},
        {"member_id": "remote", "name": "测试成员", "read_url": str(source), "online": True},
    ])

    assert set(view._room_recorders) == {"remote"}
    recorder = view._room_recorders["remote"]
    assert recorder.process is not None
    assert recorder.process.wait(timeout=15) == 0
    output = recorder.output
    assert output.is_file() and output.stat().st_size > 0
    assert output.name.startswith("ABC123_测试成员_")
    probe = subprocess.run([
        ffprobe(), "-v", "error", "-show_entries",
        "stream=codec_type", "-of", "csv=p=0", str(output),
    ], capture_output=True, text=True, check=True,
       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert {line for line in probe.stdout.splitlines() if line} == {"video", "audio"}

    view._clear_room("测试退出")
    assert not view._room_recorders
    assert view.lb_record.text() == "未加入房间"
    view.deleteLater()


def test_recorder_reports_ffmpeg_start_failure(monkeypatch, tmp_path):
    def missing_ffmpeg():
        raise FileNotFoundError("ffmpeg missing")

    monkeypatch.setattr(room_view, "ffmpeg", missing_ffmpeg)
    recorder = room_view.RoomStreamRecorder("source", tmp_path / "out.ts")
    assert recorder.start() is False
    assert recorder.state == "error"
    assert "ffmpeg missing" in recorder.error


def test_room_recording_toggle_stops_registered_recorders(qapp, app):
    view = RoomView(app)

    class StubRecorder:
        stopped = False
        size_bytes = 123
        error = ""

        def stop(self):
            self.stopped = True

        def refresh(self):
            return "recording"

    recorder = StubRecorder()
    view._room_recorders["remote"] = recorder
    view._room_record_specs["remote"] = "stream"
    view._sync_room_recording(False)
    assert recorder.stopped
    assert not view._room_recorders
    assert view.lb_record.text() == "未加入房间"
    view.stop()
    view.deleteLater()
