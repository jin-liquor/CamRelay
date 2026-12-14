"""音频管道的回归测试：静音不中断、PCM 与错误文本不共通道。

架构演进（重要，改测试前先读）
------------------------------
1. 最早：音频用**独立 ffmpeg 进程**从远端再拉一遍流（readerCount=2，带宽翻倍）。
2. 2026-12-04：改为同一个 ffmpeg 用第二根管道（stderr）输出 PCM。
3. 2026-12-05：上面这条**有严重缺陷** —— ffmpeg 在 ``-loglevel error`` 下仍往
   stderr 写错误文本，混进按固定长度读的 PCM 会永久打乱字节边界（s16le 立体声
   一个样本 4 字节，错位后不可能自愈，只能重连），听感就是"声音变噪音/中断"。
   所以音频改走**本地回环 TCP**（``tcp://127.0.0.1:<port>``），stderr 完全
   留给错误文本，``_stderr_loop`` 与 ``explain_pull_error`` 恢复正常。

断言的意图始终没变：静音时写入**等长静音数据**（保持声卡时钟连续）、
输出流不被关闭、音频来源仍在。
"""
import socket
import sys
from types import SimpleNamespace

from camrelay.player import Player


class _FakeStream:
    def __init__(self):
        self.writes = []
        self.closed = False

    def start(self):
        pass

    def write(self, data):
        self.writes.append(data)

    def stop(self):
        pass

    def close(self):
        self.closed = True


def _socket_pair():
    """造一对已连接的本地 TCP socket，模拟 ffmpeg → Player 的音频通道。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli.connect(srv.getsockname())
    conn, _ = srv.accept()
    srv.close()
    return cli, conn


def test_muted_player_writes_silence_without_stopping_audio_pipeline(monkeypatch):
    output = _FakeStream()
    monkeypatch.setitem(
        sys.modules, "sounddevice",
        SimpleNamespace(RawOutputStream=lambda **_kwargs: output),
    )

    cli, conn = _socket_pair()
    player = Player(audio=True)
    try:
        # 16 字节 PCM 后关闭发送端 → _recv_exact 先拿到 16 字节，再遇 EOF
        cli.sendall(bytes([1]) * 16)
        cli.close()

        player.set_audio_enabled(False)
        player._audio_srv = None          # 不给它重开监听
        player._wait_new_proc = lambda *_a, **_k: None

        # 第一次 accept 给出连接；第二次没有（同时把 _stop 置位）→ 循环退出。
        # 这样既验证"读到一块并写出静音"，又不会无限重连。
        calls = {"n": 0}

        def accept_once(timeout=3.0):
            calls["n"] += 1
            if calls["n"] == 1:
                return conn
            player._stop.set()
            return None

        player._accept_audio = accept_once

        player._audio_loop()

        # 静音时写入的是**等长**静音数据（不是丢弃，保持声卡时钟连续）。
        # 块大小 = 4096 帧 × 2 声道 × 2 字节 = 16384；连接在块中间结束时，
        # 已读到的半块会被静音补齐到整块（见 _recv_exact 的"半块数据不能丢"），
        # 所以这里断言"写出恰好一块全静音"，而不是原始的 16 字节。
        assert len(output.writes) == 1
        assert output.writes[0] == bytes(4096 * 2 * 2)
        assert output.closed
    finally:
        for s in (cli, conn):
            try:
                s.close()
            except OSError:
                pass


def test_pcm_channel_is_never_the_stderr_text_channel():
    """硬性回归：音频必须走 socket，命令里绝不能把 PCM 写进 stderr。

    这是 2026-12-05 那个 bug 的直接防线 —— 一旦有人把 ``pipe:2`` 写回去，
    PCM 就会和错误文本共用通道，进而永久污染音频。
    """
    p = Player(audio=True, max_width=640, max_height=360)
    p._url = "rtsp://example.invalid/live/x"
    p.width, p.height = 640, 360
    p._hw_backend = ""
    p._audio_port = 12345            # 假装已经监听好了

    cmd = p._video_cmd()
    joined = " ".join(cmd)

    # 视频仍走 stdout
    assert "pipe:1" in joined
    # 音频走本地 TCP，且不再出现 pipe:2
    assert "tcp://127.0.0.1:12345" in joined
    assert "pipe:2" not in joined, "PCM 绝不能写进 stderr：会与错误文本混流"
    # 音频编码参数仍在
    assert "s16le" in joined and "44100" in joined
