"""Tests for the audio status and reconnect logic, with a fake Settings window and log."""
import asyncio

import pytest

from MCP_Server import live_audio as la
from MCP_Server.live_window import Picture

SSL = "Solid State Logic ASIO Driver"
DRIVERS = ["Ableton Move", "Ableton Push", "HeadRush MX5 ASIO", SSL]
T = "2026-12-30T07:46:19.487013: "
START = T + "info: Started: Live 12.2.2 Build: x\n" + "".join(
    T + "info: ASIO: SInit: %d:. Asio Device: %s\n" % pair for pair in enumerate(DRIVERS))
OPEN = "".join(T + "info: " + line + "\n" for line in (
    "Audio In Out: Driver Type: ASIO", "Audio In Out: Input Device: " + SSL, "Audio In Out: Output Device: " + SSL,
    "Audio In Out: Sample Rate: 48000", "Audio In Out: Output Buffer Size: 512 Samples",
    "Audio In Out: Overall Latency: 25.7 ms",
    "ASIO: " + SSL + ": Start: finished -------------------------------------"))
OFF = "".join(T + "info: " + line + "\n" for line in (
    "ASIO: " + SSL + ": Close: finished ------", "Audio In Out: Driver Type: ASIO",
    "Audio In Out: Output Device: No Device", "Audio In Out: Overall Latency: 25.7 ms"))
DISABLED = T + "info: Message Box: Audio is disabled. Please choose an audio output device in the Audio Settings.\n"
FAILED = (T + "error: ASIO: " + SSL + ": Open failed (ASIOInit) with Error: 'ASE_NotPresent: hardware input or "
          "output is not present or available :-1000'\n" + T + "info: Message Box: Failed to open the audio device "
          + SSL + ".\n")


def test_log_states():
    on = la.parse_log(START + OPEN)
    assert (on.running, on.device, on.driver_type, on.sample_rate, on.buffer_samples, on.latency_ms) == (
        True, SSL, "ASIO", 48000, 512, 25.7)
    assert on.asio_drivers == DRIVERS
    off = la.parse_log(START + OPEN + OFF)
    assert (off.running, off.device, off.latency_ms) == (False, None, None)
    disabled = la.parse_log(START + OPEN + START + DISABLED)  # only the last start counts
    assert not disabled.running and disabled.device is None and "disabled" in disabled.problem
    failed = la.parse_log(START + OPEN + FAILED)
    assert not failed.running and "Failed to open" in failed.problem
    assert la.parse_log(START + DISABLED + OPEN).problem is None
    assert la.last_device(START + OPEN + START + OFF) == SSL


def test_choose_driver():
    assert la.choose_driver("solid state", DRIVERS, None) == SSL
    assert la.choose_driver(None, DRIVERS, SSL) == SSL
    for wanted, last in (("ableton", None), ("focusrite", None), (None, None)):
        with pytest.raises(la.LiveAudioError):
            la.choose_driver(wanted, DRIVERS, last)


BG, BOX, EDGE, TEXT = b"\x36\x36\x36\0", b"\x24\x24\x24\0", b"\x11\x11\x11\0", b"\xc8\xc8\xc8\0"


def picture(scale=1.0, shift=0, boxes=(33, 57)):
    """Settings as measured in Live: 13 px boxes, 1 px separator, optional warning text above."""
    width, height = round(la.SETTINGS_WIDTH * scale), round(300 * scale)
    rows = [BG] * height
    rows[round(18 * scale)] = BOX
    for line in range(20, 20 + shift, 15):
        for y in range(round(line * scale), round((line + 8) * scale)):
            rows[y] = TEXT
    for top in boxes:
        a, b = round((top + shift) * scale), round((top + shift + 13) * scale)
        rows[a:b] = [EDGE] + [BOX] * (b - a - 2) + [EDGE]
    return Picture(b"".join(row * width for row in rows), width, height)


@pytest.mark.parametrize("scale", [1.0, 1.25, 1.75, 2.25])
@pytest.mark.parametrize("shift", [0, 50])
def test_find_boxes(scale, shift):
    found = la.find_boxes(picture(scale, shift))
    assert len(found) == 2
    assert all(abs(y - (top + shift + 6.5) * scale) <= 2 for y, top in zip(found, (33, 57)))


class FakeLive:
    MAIN, SETTINGS, POPUP = 1, 2, 3

    def __init__(self, log, result=OPEN, rows=5, scale=1.0, is_open=False, modal=False, shift=50):
        self.log, self.result, self.rows, self.scale = log, result, rows, scale
        self.is_open, self.modal, self.shift = is_open, modal, shift
        self.list_open, self.calls = False, []

    def blocked(self):
        return self.modal

    def settings(self):
        return self.SETTINGS if self.is_open else None

    def popup(self):
        return self.POPUP if self.list_open else None

    def open_settings(self):
        self.is_open = True

    def size(self, hwnd):
        if hwnd == self.POPUP:
            return round(195 * self.scale), round((self.rows * 15 + 2) * self.scale)
        return round(556 * self.scale), round(589 * self.scale)

    def picture(self, hwnd):
        return picture(self.scale, self.shift)

    def click(self, hwnd, x, y):
        if hwnd == self.POPUP:
            row = int((y / self.scale - 1) // 15)
            self.calls.append(row)
            self.list_open = False
            with open(self.log, "a", encoding="utf-8") as handle:
                handle.write(self.result)
        elif x > 200 * self.scale:
            assert abs(y / self.scale - (57 + self.shift + 6.5)) < 5
            self.list_open = True

    def escape(self, hwnd):
        self.list_open = False

    def close(self, hwnd):
        self.is_open = False


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "Log.txt"
    path.write_text(START + OPEN + START + DISABLED, encoding="utf-8")
    return path


def reconnect(log, live, *args):
    return la.reconnect(*args, windows=live, path=log, sleep=lambda _: None)


@pytest.mark.parametrize("scale", [1.0, 1.75, 2.25])
def test_reconnect_picks_the_last_device(log, scale):
    live = FakeLive(log, scale=scale)
    result = reconnect(log, live)
    assert result["changed"] and result["state"]["device"] == SSL and result["state"]["running"]
    assert live.calls == [4] and not live.is_open


def test_settings_the_user_had_open_stays_open(log):
    live = FakeLive(log, is_open=True)
    reconnect(log, live)
    assert live.is_open


def test_already_on_does_not_touch_live(log):
    log.write_text(START + OPEN, encoding="utf-8")
    assert reconnect(log, None)["changed"] is False
    with pytest.raises(la.LiveAudioError, match="force"):
        reconnect(log, FakeLive(log), "HeadRush")


def test_reconnect_failures(log):
    with pytest.raises(la.LiveAudioError, match="dialog"):
        reconnect(log, FakeLive(log, modal=True))
    live = FakeLive(log, rows=4)
    with pytest.raises(la.LiveAudioError, match="nothing was chosen"):
        reconnect(log, live)
    assert live.calls == [] and not live.list_open and not live.is_open
    with pytest.raises(la.LiveAudioError, match="plugged in"):
        reconnect(log, FakeLive(log, result=FAILED))
    with pytest.raises(la.LiveAudioError, match="does not confirm"):
        reconnect(log, FakeLive(log, result=""))


def test_tools_are_registered():
    import MCP_Server.server as server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"get_audio_status", "reconnect_audio", "set_live_preferences", "restore_live_preferences"} <= names
