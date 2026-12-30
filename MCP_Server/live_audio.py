"""Is Live's audio on, and turning it back on (ASIO, Windows).

Live has no API for its audio device. The state comes from ``Log.txt``, where Live writes
every open/close of the driver; reconnecting picks the device in Settings > Audio through
``live_window`` (no mouse, no focus) and is only reported as done when the log confirms it.
"""
from __future__ import annotations

import os
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional, Union

from . import live_prefs
from .live_window import LiveWindowError, LiveWindows, Picture

LOG_TAIL_BYTES = 8 * 1024 * 1024
NO_DEVICE = "No Device"

# Settings window at 100% (client pixels); everything scales with the client width.
SETTINGS_WIDTH = 556
AUDIO_TAB = (25, 68)
BOX_X = 442          # a point inside the Driver Type / Audio Device boxes
BOX_PROBE_X = 525    # a column of those boxes right of the text, left of the arrow
LIST_ROW = 15
LIST_BORDER = 2


class LiveAudioError(Exception):
    """The audio state could not be read or changed."""


@dataclass
class AudioState:
    running: bool = False
    device: Optional[str] = None
    driver_type: Optional[str] = None
    sample_rate: Optional[int] = None
    buffer_samples: Optional[int] = None
    latency_ms: Optional[float] = None
    asio_drivers: list[str] = field(default_factory=list)
    problem: Optional[str] = None


_STARTED = re.compile(r": info: Started: Live ")
_INFO = re.compile(r"Audio In Out: (Driver Type|Output Device|Sample Rate|Output Buffer Size|Overall Latency): (.+?)\s*$")
_DRIVER = re.compile(r"ASIO: SInit: \d+:\. Asio Device: (.+?)\s*$")
_ACTION = re.compile(r"ASIO: .+: (Start|Stop|Close): finished")
_FAILED = re.compile(r"ASIO: (.+): Open failed .*?Error: '?(.+?)'?\s*$")
_BOX = re.compile(r"Message Box: (.+?)\s*$")


def parse_log(text: str) -> AudioState:
    """State after the last start of Live found in ``text``."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if _STARTED.search(line)]
    state = AudioState()
    for line in lines[starts[-1] if starts else 0:]:
        if match := _DRIVER.search(line):
            state.asio_drivers.append(match.group(1))
        elif match := _INFO.search(line):
            key, value = match.groups()
            if key == "Driver Type":
                state.driver_type = value
            elif key == "Output Device":
                state.device = None if value == NO_DEVICE else value
                if state.device is None:
                    state.running = False
                    state.sample_rate = state.buffer_samples = state.latency_ms = None
            elif state.device is not None:
                number = float(value.split()[0])
                if key == "Sample Rate":
                    state.sample_rate = int(number)
                elif key == "Output Buffer Size":
                    state.buffer_samples = int(number)
                else:
                    state.latency_ms = number
        elif match := _ACTION.search(line):
            state.running = match.group(1) == "Start" and state.device is not None
            if state.running:
                state.problem = None
        elif match := _FAILED.search(line):
            state.running, state.device = False, None
            state.problem = "%s did not open: %s" % match.groups()
        elif (match := _BOX.search(line)) and "audio" in match.group(1).lower():
            state.problem = match.group(1)
            if "audio is disabled" in state.problem.lower() or "temporarily disabled" in state.problem.lower():
                state.running, state.device = False, None
    return state


def log_path() -> Path:
    return live_prefs.find_preferences_file().with_name("Log.txt")


def read_log(path: Path) -> str:
    with open(path, "rb") as handle:
        handle.seek(max(0, os.path.getsize(path) - LOG_TAIL_BYTES))
        return handle.read().decode("utf-8", "replace")


def find_boxes(picture: Picture) -> list[int]:
    """Centre y of each drop-down box crossed by the probe column, top to bottom."""
    scale = picture.width / SETTINGS_WIDTH
    column = picture.column(round(BOX_PROBE_X * scale))
    background = Counter(column).most_common(1)[0][0]
    boxes, start = [], None
    for y, colour in enumerate(column + [background]):
        if colour != background:
            start = y if start is None else start
        elif start is not None:
            if 11 * scale <= y - start <= 17 * scale:
                boxes.append((start + y) // 2)
            start = None
    return boxes


def choose_driver(wanted: Optional[str], drivers: list[str], last: Optional[str]) -> str:
    if not drivers:
        raise LiveAudioError("Live's log lists no ASIO driver")
    name = (wanted or last or "").strip()
    if not name:
        raise LiveAudioError("which device? ASIO drivers here: " + ", ".join(drivers))
    exact = [d for d in drivers if d.lower() == name.lower()]
    found = exact or [d for d in drivers if name.lower() in d.lower()]
    if len(found) != 1:
        raise LiveAudioError("%r matches %d ASIO drivers; available: %s" % (name, len(found), ", ".join(drivers)))
    return found[0]


def last_device(text: str) -> Optional[str]:
    names = [m.group(2) for m in map(_INFO.search, text.splitlines()) if m and m.group(1) == "Output Device"]
    return next((n for n in reversed(names) if n != NO_DEVICE), None)


def _wait(check: Callable[[], object], timeout: float, sleep: Callable[[float], None]):
    for _ in range(max(1, round(timeout / 0.1))):
        if value := check():
            return value
        sleep(0.1)
    return check()


def audio_status(path: Union[str, Path, None] = None) -> dict:
    log = Path(path) if path else log_path()
    return {"log": str(log), **asdict(parse_log(read_log(log)))}


def reconnect(device: Optional[str] = None, force: bool = False, *, windows=None,
              path: Union[str, Path, None] = None, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Select an ASIO device in Settings > Audio; does nothing when it is already running."""
    log = Path(path) if path else log_path()
    text = read_log(log)
    before = parse_log(text)
    target = choose_driver(device, before.asio_drivers, last_device(text))
    if before.running and before.device == target:
        return {"changed": False, "note": "The audio was already on with this device.", "state": asdict(before)}
    if before.running and not force:
        raise LiveAudioError("the audio is on with %r; pass force=true to switch to %r (the sound stops for a moment)"
                             % (before.device, target))
    live = windows if windows is not None else LiveWindows()
    if live.blocked():
        raise LiveAudioError("Live is waiting for an answer in a dialog; answer it in Live first")
    offset = os.path.getsize(log)
    opened_here = live.settings() is None
    if opened_here:
        live.open_settings()
    window = _wait(live.settings, 5, sleep)
    if not window:
        raise LiveAudioError("the Settings window did not open")
    try:
        sleep(0.5)
        scale = live.size(window)[0] / SETTINGS_WIDTH
        live.click(window, round(AUDIO_TAB[0] * scale), round(AUDIO_TAB[1] * scale))
        sleep(0.6)
        boxes = find_boxes(live.picture(window))
        if len(boxes) < 2:
            raise LiveAudioError("the Audio Device box was not found in Settings > Audio")
        live.click(window, round(BOX_X * scale), boxes[1])
        popup = _wait(live.popup, 3, sleep)
        if not popup:
            raise LiveAudioError("the Audio Device list did not open")
        # The list is "No Device" plus the drivers in the order of the log; its height proves the count.
        rows = len(before.asio_drivers) + 1
        height = live.size(popup)[1]
        if abs(height - (rows * LIST_ROW + LIST_BORDER) * scale) > 0.4 * LIST_ROW * scale:
            live.escape(popup)
            raise LiveAudioError("the Audio Device list does not have the %d expected rows (is Driver Type ASIO?); "
                                 "nothing was chosen" % rows)
        row = before.asio_drivers.index(target) + 1
        live.click(popup, round(40 * scale), round(height * (row + 0.5) / rows))

        def outcome() -> Optional[AudioState]:
            with open(log, "rb") as handle:
                handle.seek(offset)
                fresh = handle.read().decode("utf-8", "replace")
            state = parse_log(fresh)
            state.asio_drivers = before.asio_drivers
            return state if state.problem or (state.running and state.device == target) else None

        after = _wait(outcome, 15, sleep)
    finally:
        if opened_here:
            still = live.settings()
            if still:
                live.close(still)
    if after is None:
        raise LiveAudioError("the device was chosen, but Live's log does not confirm that it opened")
    if after.problem:
        raise LiveAudioError("%s (is the interface plugged in and switched on? Live may be showing a dialog)"
                             % after.problem)
    return {"changed": True, "note": "Confirmed in Live's log.", "state": asdict(after)}
