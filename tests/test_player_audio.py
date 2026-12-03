import sys
from types import SimpleNamespace

from camrelay import player as player_module
from camrelay.player import Player


def test_muted_player_writes_silence_without_stopping_audio_pipeline(monkeypatch):
    class OutputStream:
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

    output = OutputStream()
    monkeypatch.setitem(
        sys.modules, "sounddevice",
        SimpleNamespace(RawOutputStream=lambda **_kwargs: output),
    )
    player = Player(audio=True)
    player._aproc = SimpleNamespace(stdout=object())
    player.set_audio_enabled(False)
    payloads = iter((bytes([1]) * 16, None))
    monkeypatch.setattr(player_module, "_read_exact", lambda *_args: next(payloads))

    player._audio_loop()

    assert output.writes == [bytes(16)]
    assert output.closed
    assert player._aproc is not None
