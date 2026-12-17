"""Claude no Live: one global Claude Code session that comes up with Ableton Live.

Pieces (this folder; installed to %LOCALAPPDATA%\\ableton-mcp-jj\\terminal):
  companion.py  background process (pythonw from the Startup folder, never elevated):
                - owns ONE Claude Code session in a pseudo console (ConPTY) and serves it on
                  127.0.0.1 to any number of viewers (ring buffer replay on attach);
                - watches Ableton Live: starts the session when Live opens, docks the device's
                  floating window, and opens the plan B window when the set has no device.
  device.py     builds "Claude no Live.amxd" (Max for Live): a floating window inside Live with
                the session (jweb + xterm.js) and a small status view that also tells the
                companion the device is loaded.
  attach.py     plan B: console client shown in Windows Terminal, attached to the same session.
  web/          the page used by the device (xterm.js 5.5.0).

Security: binds 127.0.0.1 only; checks Host (DNS rebinding); every request needs the secret in
%LOCALAPPDATA% (only this user can read it, so other accounts and services on the PC cannot reach
the session); browser connections must come from this origin; refuses to run elevated; the
session runs unelevated and without the parent's Claude Code session variables.

Commands:
  python companion.py install [--start] | start | stop | status | uninstall
  pythonw companion.py run          (what the Startup shortcut runs)
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import ctypes
import hmac
import importlib.util
import json
import logging
import logging.handlers
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

APP = "Claude no Live"
HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
LIVE_CLASS = "Ableton Live Window Class"
TERMINAL_CLASS = "CASCADIA_HOSTING_WINDOW_CLASS"
MUTEX_NAME = "Local\\ableton-mcp-jj-claude-no-live"
SHORTCUT_NAME = "Claude no Live.lnk"
REQUIREMENTS = ["aiohttp==3.14.5", "pywinpty==3.1.2"]
POLL_SECONDS = 0.25
LIVE_GONE_SECONDS = 3.0
LAUNCH_TIMEOUT_SECONDS = 25.0
RECT_SETTLE_SECONDS = 1.5
DEVICE_WINDOW_SETTLE_SECONDS = 0.8
DEVICE_GRACE_SECONDS = 6.0      # Live set loaded this long and no device -> plan B
LESSON_RECHECK_SECONDS = 5.0    # look for the Lessons panel at least this often while a terminal is shown
LESSON_MIN_INTERVAL = 1.0       # ...and at most this often after a click or a resize
LESSON_TOLERANCE = 8            # px; Live's focus outline shifts the panel edges by ~5 px
LESSON_RESTORE_GRACE = 1.0      # s after Live comes back from minimized before looking at the panel
PRESENCE_TTL_SECONDS = 6.0      # device ping older than this = device gone
BUFFER_CHARS = 400_000
CONTROL_PREFIX = "\x00"         # frames starting with NUL are JSON control messages, not terminal output
# What the AbletonMCP_JJ Remote Script is doing arrives as UDP datagrams on the same port number
# (see status_relay_payload in its __init__.py) and is painted in a strip under the terminal.
MCP_STATUS_KINDS = ("action", "progress", "done", "fail")
MCP_STATUS_MAX_BYTES = 4096
MCP_STATUS_MAX_TEXT = 300

SESSION_ENV = {
    "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_BRIDGE_SESSION_ID",
    "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_MESSAGING_TOKEN",
}

DEFAULT_PROMPT = (
    "Esta sessão do Claude Code é a \"Claude no Live\": abre junto com o Ableton Live e aparece numa "
    "janela dentro dele (device \"Claude no Live\" no Main) ou, em sets sem o device, numa janela do "
    "Windows Terminal. É a mesma sessão nos dois lugares. Os pedidos aqui são sobre o Live: a skill "
    "`ableton-live` já vem carregada logo abaixo. Há dois MCPs: AbletonMCP (1.8.1, porta 9877) e "
    "AbletonMCP-dev (o fork, porta 9878). "
    "Esta sessão roda sem privilégio de administrador; para instalar ou remover plugins, sugira o perfil "
    "\"Claude (Admin, Remote Control)\".\n"
)

DEFAULTS: dict = {
    "title": APP,
    "window_name": "claude-no-live",
    "cwd": r"C:\WINDOWS\system32",
    # Same flags as the user's Windows Terminal profile "Claude (Admin, Remote Control)".
    "claude": ["claude", "--dangerously-skip-permissions", "--remote-control", APP, "-n", APP],
    "use_mcp_config": True,
    "use_prompt_file": True,       # --append-system-prompt-file session-prompt.md
    "preload_skill": "ableton-live",   # its SKILL.md goes into that prompt ("" = none)
    "port": 9879,
    "width_fraction": 0.32,
    "rects": {},                # "<kind>@<monitor w>x<monitor h>": [x, y, w, h]
}


# ============================================================================ pure helpers
def base_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ableton-mcp-jj" / "terminal"


def merged_config(raw: dict | None) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    for key, value in (raw or {}).items():
        if key in cfg:
            cfg[key] = value
    if not isinstance(cfg["rects"], dict):
        cfg["rects"] = {}
    return cfg


def ps_quote(token: str) -> str:
    return "'" + str(token).replace("'", "''") + "'"


def claude_tokens(cfg: dict, base: Path) -> list[str]:
    tokens = [str(t) for t in cfg["claude"]]
    if cfg.get("use_mcp_config"):
        tokens += ["--mcp-config", str(base / "mcp-live.json")]
    if cfg.get("use_prompt_file"):
        tokens += ["--append-system-prompt-file", str(base / "session-prompt.md")]
    return tokens


def skill_preamble(name: str, skill_dir: Path, text: str) -> str:
    """The skill's SKILL.md as it would be loaded by the Skill tool: frontmatter dropped, base
    directory stated so references/ and scripts/ resolve."""
    body = text.lstrip("﻿")
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            body = body[end + 4:]
    return (f"# Skill `{name}` (já carregada nesta sessão)\n"
            f"Base directory for this skill: {skill_dir}\n"
            "Os caminhos `references/` e `scripts/` abaixo são relativos a essa pasta; leia-os conforme o "
            "roteiro. Não é preciso invocar a skill de novo.\n\n" + body.strip() + "\n")


def compose_session_prompt(base: Path, cfg: dict, skills_root: Path | None = None) -> Path:
    """Written before every new session: prompt-live.md (his text) + the current SKILL.md of the
    preloaded skill, so a skill update shows up in the next session."""
    parts = []
    custom = base / "prompt-live.md"
    if custom.exists():
        parts.append(custom.read_text(encoding="utf-8").strip() + "\n")
    name = cfg.get("preload_skill")
    if name:
        skill_dir = (skills_root or Path.home() / ".claude" / "skills") / name
        skill = skill_dir / "SKILL.md"
        if skill.exists():
            parts.append(skill_preamble(name, skill_dir, skill.read_text(encoding="utf-8")))
    out = base / "session-prompt.md"
    out.write_text("\n".join(parts), encoding="utf-8")
    return out


def encode_powershell(command: str) -> str:
    return base64.b64encode(command.encode("utf-16-le")).decode("ascii")


def session_argv(cfg: dict, base: Path) -> list[str]:
    """PowerShell -NoExit, like the user's profile: after `claude` exits, a prompt is left."""
    command = "& " + " ".join(ps_quote(t) for t in claude_tokens(cfg, base))
    return ["powershell.exe", "-NoLogo", "-NoExit", "-EncodedCommand", encode_powershell(command)]


def wt_args(cfg: dict, python_exe: Path, attach_py: Path) -> list[str]:
    return ["wt.exe", "-w", cfg["window_name"], "new-tab", "--title", cfg["title"],
            "--suppressApplicationTitle", "-d", cfg["cwd"], str(python_exe), "-I", str(attach_py)]


def child_env(environ: dict) -> dict:
    env = {k: v for k, v in environ.items() if k not in SESSION_ENV}
    env.setdefault("COLORTERM", "truecolor")
    return env


def key_ok(given: str | None, secret: str) -> bool:
    return bool(given) and bool(secret) and hmac.compare_digest(str(given), secret)


def parse_mcp_status(data: bytes, secret: str, now: float) -> dict | None:
    """One datagram from the Remote Script -> {"text", "kind", "at"}, or None when it is not ours."""
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MCP_STATUS_MAX_BYTES:
        return None
    try:
        message = json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(message, dict) or message.get("v") != 1 or not key_ok(message.get("k"), secret):
        return None
    text = message.get("text")
    if not isinstance(text, str):
        return None
    text = " ".join(text.split())[:MCP_STATUS_MAX_TEXT]
    if not text:
        return None
    kind = message.get("kind")
    return {"text": text, "kind": kind if kind in MCP_STATUS_KINDS else "action", "at": now}


def host_ok(host: str | None, port: int) -> bool:
    return host in (f"127.0.0.1:{port}", f"localhost:{port}")


def origin_ok(origin: str | None, port: int) -> bool:
    """Native clients send no Origin; browsers always do, and it must be this server."""
    return origin is None or origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")


def default_rect(work: tuple[int, int, int, int], fraction: float) -> list[int]:
    left, top, right, bottom = work
    fraction = min(max(float(fraction), 0.15), 0.6)
    width = min(max(int(round((right - left) * fraction)), 480), right - left)
    return [right - width, top, width, bottom - top]


def monitor_key(kind: str, monitor: tuple[int, int, int, int]) -> str:
    left, top, right, bottom = monitor
    return f"{kind}@{right - left}x{bottom - top}"


def rect_fits(rect, monitor: tuple[int, int, int, int]) -> bool:
    if not (isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, int) for v in rect)):
        return False
    x, y, w, h = rect
    if w < 200 or h < 150:
        return False
    left, top, right, bottom = monitor
    ix = max(0, min(x + w, right) - max(x, left))
    iy = max(0, min(y + h, bottom) - max(y, top))
    return ix * iy >= 0.6 * w * h


def choose_rect(cfg: dict, kind: str, monitor, work) -> list[int]:
    saved = cfg.get("rects", {}).get(monitor_key(kind, monitor))
    return saved if rect_fits(saved, monitor) else default_rect(work, cfg["width_fraction"])


def wants_topmost(fg_hwnd: int, fg_pid: int, term_hwnd: int, live_pid: int | None) -> bool:
    if not fg_hwnd:
        return False
    return fg_hwnd == term_hwnd or (live_pid is not None and fg_pid == live_pid)


def device_slot_below(fg_hwnd: int, fg_pid: int, live_pid: int | None) -> int | None:
    """Where the device's window goes when it loses Max's topmost flag.

    Live (or one of its plugin windows) in front: nowhere special, the window stays among Live's
    owned windows and the one clicked last wins. Another app in front: under that app.
    """
    if not fg_hwnd or fg_pid == live_pid:
        return None
    return fg_hwnd


def plan_b_action(*, live_ready_for: float | None, device_present: bool, device_absent_for: float,
                  wt_open: bool, dismissed: bool, grace: float = DEVICE_GRACE_SECONDS) -> str | None:
    """'open' the Windows Terminal viewer, 'close' it, or None.

    live_ready_for: seconds since Live's main window got its current title (a set finished
    loading), None while Live is closed or still loading. dismissed: the user closed the plan B
    window in this set, so do not insist.
    """
    if device_present:
        return "close" if wt_open else None
    if (live_ready_for is not None and live_ready_for >= grace and device_absent_for >= grace
            and not wt_open and not dismissed):
        return "open"
    return None


def capture_readable(px: bytes, w: int, h: int) -> bool:
    """Whether a capture of Live's window can tell if the Lessons panel is there.

    Not when Live is minimized (Windows reports a ~160x28 window) or when the image is blank (one
    color everywhere, e.g. black under a remote session without a monitor). Such a capture must
    not count as "he closed Help", or the terminal goes off and stays off when Live comes back.
    """
    if w < 200 or h < 200 or len(px) < w * h * 4:
        return False
    first = px[0:3]
    step = max(1, (w * h) // 997)        # ~1000 pixels spread over the image
    return any(px[k * 4:k * 4 + 3] != first for k in range(0, w * h, step))


def find_lesson_panel(px: bytes, w: int, h: int) -> tuple[int, int, int, int] | None:
    """Rect (x, y, w, h) of Live's Lessons/Help panel inside a capture of Live's main window.

    `px` is top-down BGRA (GetDIBits). Live separates panels with a dark gap (15-20 px, the same
    color everywhere); only the focused panel gets a light outline, drawn inside that gap. So the
    signature is the gap: from the right edge there is the window frame (black), a gap, the
    rightmost panel, and another gap. A column belongs to a gap when it has the gap color on 40
    rows spread over 30-90% of the height. The focus outline shifts the edges by up to ~5 px, so
    callers should compare rects with a tolerance. Returns None when the rightmost panel is not a
    narrow side panel (Lessons closed: the rightmost panel is then the whole Arrangement/Session).
    """
    if w < 200 or h < 200 or len(px) < w * h * 4:
        return None
    rows = [int(h * (0.30 + 0.60 * k / 39)) for k in range(40)]

    def color(x: int, y: int) -> tuple[int, int, int]:
        i = (y * w + x) * 4
        return px[i + 2], px[i + 1], px[i]

    cache: dict[int, tuple | None] = {}

    def uniform(x: int):
        if x not in cache:
            first = color(x, rows[0])
            cache[x] = first if all(color(x, y) == first for y in rows[1:]) else None
        return cache[x]

    x = w - 1
    while x > 0 and uniform(x) is not None and sum(uniform(x)) < 15:
        x -= 1                                    # window frame
    gap = uniform(x)
    if gap is None:
        return None
    run_end = x
    while x > 0 and uniform(x) == gap:
        x -= 1
    if run_end - x < 6:
        return None                               # not a gap: no frame/gap structure here
    right = x
    limit = int(w * 0.5)
    while x > limit:
        if all(uniform(x - k) == gap for k in range(6)):
            break                                 # the gap on the left of the panel
        x -= 1
    else:
        return None
    left = x + 1
    probe = min(left + 2, right)
    top = bottom = h // 2
    while top > 0 and color(probe, top - 1) != gap:
        top -= 1
    while bottom < h - 1 and color(probe, bottom + 1) != gap:
        bottom += 1
    width, height = right - left + 1, bottom - top + 1
    if not (0.05 * w <= width <= 0.45 * w and height >= 0.5 * h):
        return None
    return left, top, width, height


def find_content_top(px: bytes, w: int, h: int, rect: tuple[int, int, int, int]) -> int:
    """First row below the panel's title bar ("Live 12 Lessons", with its X), so the terminal can
    start there and leave the X clickable. The title bar is a run of >= 12 rows of one color that
    starts at the top of the panel; probes in the middle and right part avoid the title text."""
    left, top, width, height = rect

    def color(x: int, y: int) -> tuple[int, int, int]:
        i = (y * w + x) * 4
        return px[i + 2], px[i + 1], px[i]

    ends = []
    limit = min(top + 150, h)
    for frac in (0.5, 0.6, 0.7, 0.8):
        x = left + int(width * frac)
        if not 0 <= x < w:
            continue
        y = top
        while y <= top + 15 and y < limit:        # skip the focus outline above the bar
            c, end = color(x, y), y
            while end + 1 < limit and color(x, end + 1) == c:
                end += 1
            if end - y + 1 >= 12:
                ends.append(end)
                break
            y = end + 1
    if not ends:
        return top
    best = max(set(ends), key=lambda e: (ends.count(e), e))
    return best + 1


OPEN_HELP_RETRY_SECONDS = 5.0


def lessons_decision(*, visible: bool, lesson: bool, lost: bool, seen: bool, checked: bool,
                     live_front: bool, since_attempt: float) -> tuple[bool, bool, bool]:
    """What to do with the device's terminal window -> (show_window, new_visible, open_help).

    visible: the user's wish (Terminal button / Ctrl+Alt+C). lesson: the Lessons panel is there now.
    lost: it was there and disappeared (confirmed twice): he closed Help, so the terminal goes off.
    seen: the panel was seen since Live opened; then a missing panel is not reopened behind his back.
    checked: a detection ran after the set loaded. live_front: Live is the active app (keys go there).
    """
    if lesson:
        return visible, visible, False
    if lost and visible:
        return False, False, False
    open_help = (visible and not seen and checked and live_front
                 and since_attempt >= OPEN_HELP_RETRY_SECONDS)
    return False, visible, open_help


class RingBuffer:
    """Last `limit` characters of terminal output, replayed to viewers that attach later."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.chunks: collections.deque[str] = collections.deque()
        self.size = 0

    def append(self, chunk: str) -> None:
        self.chunks.append(chunk)
        self.size += len(chunk)
        while self.size > self.limit and len(self.chunks) > 1:
            self.size -= len(self.chunks.popleft())
        if self.size > self.limit:
            only = self.chunks.popleft()[-self.limit:]
            self.chunks.append(only)
            self.size = len(only)

    def clear(self) -> None:
        self.chunks.clear()
        self.size = 0

    def text(self) -> str:
        return "".join(self.chunks)


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def ensure_secret(base: Path) -> str:
    """Per-install secret; starts with a letter so Max reads it as a symbol."""
    path = base / "secret.txt"
    try:
        value = path.read_text(encoding="ascii").strip()
        if len(value) >= 33 and value[0] == "k" and value[1:].isalnum():
            return value
    except OSError:
        pass
    value = "k" + secrets.token_hex(24)
    path.write_text(value + "\n", encoding="ascii")
    return value


# ============================================================================ Win32
class Win32:
    HWND_TOPMOST, HWND_NOTOPMOST, HWND_BOTTOM = -1, -2, 1
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40
    WM_CLOSE = 0x10

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    def __init__(self) -> None:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001 - already set
            pass
        u = self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindow.restype = wintypes.HWND
        u.GetForegroundWindow.restype = wintypes.HWND
        u.MonitorFromWindow.restype = wintypes.HANDLE
        u.MonitorFromPoint.restype = wintypes.HANDLE

    def text(self, hwnd) -> str:
        buf = ctypes.create_unicode_buffer(512)
        self.user32.GetWindowTextW(hwnd, buf, 512)
        return buf.value

    def cls(self, hwnd) -> str:
        buf = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def pid(self, hwnd) -> int:
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def rect(self, hwnd) -> list[int]:
        r = wintypes.RECT()
        self.user32.GetWindowRect(hwnd, ctypes.byref(r))
        return [r.left, r.top, r.right - r.left, r.bottom - r.top]

    def client_logical(self, hwnd) -> tuple[int, int]:
        r = wintypes.RECT()
        self.user32.GetClientRect(hwnd, ctypes.byref(r))
        try:
            scale = self.user32.GetDpiForWindow(hwnd) / 96.0 or 1.0
        except Exception:  # noqa: BLE001
            scale = 1.0
        return int((r.right - r.left) / scale), int((r.bottom - r.top) / scale)

    def top_windows(self) -> list[tuple[int, str, str, int]]:
        found: list[tuple[int, str, str, int]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            if self.user32.IsWindowVisible(hwnd):
                found.append((hwnd, self.cls(hwnd), self.text(hwnd), self.pid(hwnd)))
            return True

        self.user32.EnumWindows(cb, 0)
        return found

    def alive(self, hwnd) -> bool:
        return bool(hwnd) and bool(self.user32.IsWindow(hwnd))

    def visible(self, hwnd) -> bool:
        return bool(self.user32.IsWindowVisible(hwnd))

    def owner(self, hwnd) -> int:
        return self.user32.GetWindow(hwnd, 4) or 0          # GW_OWNER

    def set_owner(self, hwnd, owner) -> None:
        """Owned windows stay above their owner and minimize with it, like plugin windows."""
        self.user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        self.user32.SetWindowLongPtrW(hwnd, -8, owner or 0)  # GWLP_HWNDPARENT

    def is_topmost(self, hwnd) -> bool:
        return bool(self.user32.GetWindowLongW(hwnd, -20) & 0x8)  # WS_EX_TOPMOST

    def show(self, hwnd, on: bool) -> None:
        self.user32.ShowWindow(hwnd, 8 if on else 0)  # SW_SHOWNA / SW_HIDE

    def foreground(self) -> tuple[int, int]:
        hwnd = self.user32.GetForegroundWindow() or 0
        return hwnd, (self.pid(hwnd) if hwnd else 0)

    def monitor_of(self, hwnd) -> tuple[tuple, tuple]:
        if hwnd:
            handle = self.user32.MonitorFromWindow(hwnd, 2)
        else:
            handle = self.user32.MonitorFromPoint(wintypes.POINT(0, 0), 1)
        info = self.MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        self.user32.GetMonitorInfoW(handle, ctypes.byref(info))
        m, w = info.rcMonitor, info.rcWork
        return (m.left, m.top, m.right, m.bottom), (w.left, w.top, w.right, w.bottom)

    def place(self, hwnd, rect) -> None:
        x, y, w, h = rect
        self.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        self.user32.SetWindowPos(hwnd, None, x, y, w, h, self.SWP_NOACTIVATE | self.SWP_SHOWWINDOW)

    def is_above(self, hwnd, other) -> bool:
        current = hwnd
        for _ in range(4096):
            current = self.user32.GetWindow(current, 2)  # GW_HWNDNEXT
            if not current:
                return False
            if current == other:
                return True
        return False

    def set_topmost(self, hwnd, on: bool, below=None) -> None:
        flags = self.SWP_NOMOVE | self.SWP_NOSIZE | self.SWP_NOACTIVATE
        self.user32.SetWindowPos(hwnd, self.HWND_TOPMOST if on else self.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        if not on and below:
            # NOTOPMOST alone leaves the window above the app the user just switched to; slot it
            # under that app, or at the bottom when Windows refuses (elevated app, UIPI).
            ok = self.user32.SetWindowPos(hwnd, below, 0, 0, 0, 0, flags)
            if not ok or self.is_above(hwnd, below):
                self.user32.SetWindowPos(hwnd, self.HWND_BOTTOM, 0, 0, 0, 0, flags)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                    ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    def capture(self, hwnd) -> tuple[bytes, int, int] | None:
        """Live's own rendering of a window (PW_RENDERFULLCONTENT), even where other windows cover it."""
        u, g = self.user32, ctypes.windll.gdi32
        _, _, w, h = self.rect(hwnd)
        if w <= 0 or h <= 0:
            return None
        hdc = u.GetWindowDC(hwnd)
        mdc = g.CreateCompatibleDC(hdc)
        bmp = g.CreateCompatibleBitmap(hdc, w, h)
        old = g.SelectObject(mdc, bmp)
        try:
            if not u.PrintWindow(hwnd, mdc, 2):
                return None
            info = self.BITMAPINFOHEADER(ctypes.sizeof(self.BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
            buf = ctypes.create_string_buffer(w * h * 4)
            g.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(info), 0)
            return buf.raw, w, h
        finally:
            g.SelectObject(mdc, old)
            g.DeleteObject(bmp)
            g.DeleteDC(mdc)
            u.ReleaseDC(hwnd, hdc)

    def lbutton_down(self) -> bool:
        return bool(self.user32.GetAsyncKeyState(0x01) & 0x8000)

    def iconic(self, hwnd) -> bool:
        return bool(self.user32.IsIconic(hwnd))

    def iconic_or_zoomed(self, hwnd) -> bool:
        return bool(self.user32.IsIconic(hwnd) or self.user32.IsZoomed(hwnd))

    def close(self, hwnd) -> None:
        self.user32.PostMessageW(hwnd, self.WM_CLOSE, 0, 0)

    def single_instance(self) -> bool:
        self._mutex = self.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return self.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS

    def process_alive(self, pid: int) -> bool:
        handle = self.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = wintypes.DWORD()
        self.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        self.kernel32.CloseHandle(handle)
        return code.value == 259

    @staticmethod
    def is_elevated() -> bool:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:  # noqa: BLE001
            return False


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def send_combo(combo: str) -> None:
    """Press a key combination with real scan codes (e.g. "alt+h", "enter")."""
    user32 = ctypes.windll.user32
    names = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "enter": 0x0D, "esc": 0x1B}
    vks = [names.get(k) or (user32.VkKeyScanW(ord(k)) & 0xFF) for k in combo.lower().split("+")]

    def key(vk: int, up: bool) -> None:
        inp = INPUT(type=1)
        inp.ki = KEYBDINPUT(wVk=vk, wScan=user32.MapVirtualKeyW(vk, 0), dwFlags=0x2 if up else 0, time=0, dwExtraInfo=0)
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    for vk in vks:
        key(vk, False)
        time.sleep(0.02)
    for vk in reversed(vks):
        key(vk, True)
        time.sleep(0.02)


class Hotkey:
    """Ctrl+Alt+C, registered only while Live (or the plan B window) is the active app, so other
    programs keep the combination. Its own thread, because RegisterHotKey belongs to the thread
    that runs the message loop."""

    MODS = 0x0001 | 0x0002 | 0x4000      # MOD_ALT | MOD_CONTROL | MOD_NOREPEAT
    VK = 0x43                            # C
    WM_HOTKEY, WM_ON, WM_OFF = 0x0312, 0x8001, 0x8002

    def __init__(self, log: logging.Logger) -> None:
        self.log = log
        self.pressed = threading.Event()
        self.ready = threading.Event()
        self.thread_id = 0
        self.wanted = False
        self.failed_logged = False
        threading.Thread(target=self._run, name="hotkey", daemon=True).start()
        self.ready.wait(5)

    def _run(self) -> None:
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        self.thread_id = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)   # create the message queue
        self.ready.set()
        registered = False
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY:
                self.pressed.set()
            elif msg.message == self.WM_ON and not registered:
                registered = bool(user32.RegisterHotKey(None, 1, self.MODS, self.VK))
                if not registered and not self.failed_logged:
                    self.failed_logged = True
                    self.log.warning("Ctrl+Alt+C já está em uso por outro programa; atalho desativado")
            elif msg.message == self.WM_OFF and registered:
                user32.UnregisterHotKey(None, 1)
                registered = False

    def want(self, on: bool) -> None:
        if on != self.wanted and self.thread_id:
            self.wanted = on
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, self.WM_ON if on else self.WM_OFF, 0, 0)

    def take(self) -> bool:
        if self.pressed.is_set():
            self.pressed.clear()
            return True
        return False


# ============================================================================ session hub
class Viewer:
    def __init__(self, ws, kind: str) -> None:
        self.ws = ws
        self.kind = kind
        self.queue: asyncio.Queue = asyncio.Queue()
        self.size: tuple[int, int] | None = None


class McpStatusProtocol(asyncio.DatagramProtocol):
    """Status lines from the Remote Script (127.0.0.1 only); anything else is dropped."""

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub

    def datagram_received(self, data: bytes, addr) -> None:
        if not addr or addr[0] != "127.0.0.1":
            return
        status = parse_mcp_status(data, self.hub.secret, time.time())
        if status is not None:
            self.hub._on_mcp_status(status)

    def error_received(self, exc) -> None:  # e.g. ICMP port unreachable echoed back on Windows
        pass


class Hub:
    """The global session and the local server that shows it (runs on its own thread/loop)."""

    def __init__(self, cfg: dict, base: Path, secret: str, log: logging.Logger) -> None:
        self.cfg, self.base, self.secret, self.log = cfg, base, secret, log
        self.port = int(cfg.get("port", 9879))
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ready = threading.Event()
        self.error: str | None = None
        self.proc = None
        self.buffer = RingBuffer(BUFFER_CHARS)
        self.viewers: dict[int, Viewer] = {}
        self.active: int | None = None
        self.size = (110, 36)
        self.status_count = 0
        self.last_ping = -1e9
        self.termsize: tuple[int, int] | None = None
        self.device_visible = True      # the device's "Terminal" button / Ctrl+Alt+C
        self.lessons_open = True        # Lessons panel found (for the device's status line)
        self.mcp_status: dict | None = None   # last line from the Remote Script (strip under the terminal)

    # ---- called from the window thread
    def start(self) -> bool:
        threading.Thread(target=self._thread, name="hub", daemon=True).start()
        self.ready.wait(15)
        return self.error is None and self.loop is not None

    def ensure_session(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self._ensure_session)

    def device_present(self, now: float) -> bool:
        return self.status_count > 0 or (now - self.last_ping) < PRESENCE_TTL_SECONDS

    def set_termsize(self, size: tuple[int, int]) -> None:
        if self.loop and size != self.termsize:
            self.loop.call_soon_threadsafe(self._set_termsize, size)

    def set_device_visible(self, visible: bool) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self._apply_visible, visible)

    def _apply_visible(self, visible: bool) -> None:
        self.device_visible = visible
        self._push_status()

    def set_lessons(self, open_: bool) -> None:
        if self.loop and open_ != self.lessons_open:
            self.lessons_open = open_
            self.loop.call_soon_threadsafe(self._push_status)

    def terminal_viewers(self) -> int:
        return sum(1 for v in list(self.viewers.values()) if v.kind != "status")

    # ---- server
    def _thread(self) -> None:
        from aiohttp import web

        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        app = web.Application()
        app.router.add_get("/", self._page)
        app.router.add_get("/static/{name}", self._static)
        app.router.add_get("/presence", self._presence)
        app.router.add_get("/ws", self._ws)
        runner = web.AppRunner(app, access_log=None)
        self.loop.run_until_complete(runner.setup())
        try:
            self.loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", self.port).start())
        except OSError as error:
            self.error = f"porta {self.port} ocupada? {error}"
            self.log.error(self.error)
            self.ready.set()
            return
        try:
            self.loop.run_until_complete(self.loop.create_datagram_endpoint(
                lambda: McpStatusProtocol(self), local_addr=("127.0.0.1", self.port)))
        except OSError as error:
            self.log.warning("sem a faixa do MCP: UDP %s indisponível (%s)", self.port, error)
        self.ready.set()
        self.log.info("servidor em 127.0.0.1:%s", self.port)
        self.loop.run_forever()

    def _guard(self, request, need_key: bool = True) -> None:
        from aiohttp import web

        if not host_ok(request.headers.get("Host"), self.port):
            raise web.HTTPForbidden(text="host")
        if need_key and not key_ok(request.query.get("k"), self.secret):
            raise web.HTTPForbidden(text="key")

    async def _page(self, request):
        from aiohttp import web

        self._guard(request)
        if request.headers.get("Sec-Fetch-Site") == "cross-site" or request.headers.get("Sec-Fetch-Dest") in ("iframe", "frame"):
            raise web.HTTPForbidden(text="navigation")
        view = request.query.get("view", "terminal")
        if view not in ("terminal", "status"):
            raise web.HTTPBadRequest(text="view")
        cfg = json.dumps({"k": self.secret, "view": view}).replace("<", "\\u003c")
        html = (WEB / "index.html").read_text(encoding="utf-8").replace("__CFG__", cfg)
        return web.Response(text=html, content_type="text/html", headers={
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                f"connect-src ws://127.0.0.1:{self.port} ws://localhost:{self.port}; font-src 'self'; "
                "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
            "X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def _static(self, request):
        from aiohttp import web

        self._guard(request, need_key=False)
        name = request.match_info["name"]
        if name not in ("xterm.js", "xterm.css", "addon-fit.js", "app.js"):
            raise web.HTTPNotFound()
        return web.FileResponse(WEB / name, headers={"Cache-Control": "no-store"})

    async def _presence(self, request):
        from aiohttp import web

        self._guard(request)
        self.last_ping = time.monotonic()
        return web.Response(status=204)

    async def _ws(self, request):
        from aiohttp import WSMsgType, web

        self._guard(request)
        if not origin_ok(request.headers.get("Origin"), self.port):
            raise web.HTTPForbidden(text="origin")
        kind = request.query.get("kind", "terminal")
        if kind not in ("terminal", "attach", "status"):
            raise web.HTTPBadRequest(text="kind")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
        await ws.prepare(request)
        viewer = Viewer(ws, kind)
        vid = id(viewer)
        self.viewers[vid] = viewer
        writer = asyncio.ensure_future(self._writer(viewer))
        first_size = True
        if kind == "status":
            self.status_count += 1
            self._push_status()
        else:
            self._ensure_session()
            snapshot = self.buffer.text()
            if snapshot:
                viewer.queue.put_nowait(snapshot)
            if kind == "terminal" and self.termsize:
                viewer.queue.put_nowait(CONTROL_PREFIX + json.dumps({"termsize": list(self.termsize)}))
            if kind == "terminal" and self.mcp_status:
                viewer.queue.put_nowait(self._mcp_frame())
            self.active = vid
            self._push_status()
        self.log.info("tela conectada (%s); telas: %s", kind, len(self.viewers))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                if kind == "status":
                    if data.get("t") == "vis":
                        self.device_visible = bool(data.get("on"))
                        self.log.info("botão Terminal: %s", "ligado" if self.device_visible else "desligado")
                        self._push_status()
                    continue
                kind_msg = data.get("t")
                if kind_msg == "i" and isinstance(data.get("d"), str):
                    if self.active != vid and viewer.size:
                        self.active = vid
                        self._resize(*viewer.size)
                    self._input(data["d"])
                elif kind_msg == "r":
                    cols, rows = data.get("c"), data.get("r")
                    if isinstance(cols, int) and isinstance(rows, int) and 10 <= cols <= 500 and 4 <= rows <= 300:
                        viewer.size = (cols, rows)
                        if self.active == vid:
                            self._resize(cols, rows, nudge=first_size)
                        first_size = False
                elif kind_msg == "f" and viewer.size:
                    self.active = vid
                    self._resize(*viewer.size)
        finally:
            self.viewers.pop(vid, None)
            viewer.queue.put_nowait(None)
            writer.cancel()
            if kind == "status":
                self.status_count -= 1
            if self.active == vid:
                others = [k for k, v in self.viewers.items() if v.kind != "status" and v.size]
                self.active = others[-1] if others else None
                if self.active:
                    self._resize(*self.viewers[self.active].size)
            self._push_status()
            self.log.info("tela desconectada (%s); telas: %s", kind, len(self.viewers))
        return ws

    async def _writer(self, viewer: Viewer) -> None:
        while True:
            item = await viewer.queue.get()
            if item is None:
                return
            try:
                await viewer.ws.send_str(item)
            except Exception:  # noqa: BLE001 - viewer went away
                return

    # ---- session
    def _ensure_session(self) -> None:
        if self.proc is not None and self.proc.isalive():
            return
        from winpty import PtyProcess

        cols, rows = self.size
        try:
            compose_session_prompt(self.base, self.cfg)
        except OSError as error:
            self.log.error("não consegui montar o prompt da sessão (skill): %s", error)
        try:
            self.proc = PtyProcess.spawn(session_argv(self.cfg, self.base), cwd=self.cfg["cwd"],
                                         env=child_env(dict(os.environ)), dimensions=(rows, cols))
        except Exception as error:  # noqa: BLE001
            self.log.error("não consegui abrir a sessão: %s", error)
            self.proc = None
            return
        self.buffer.clear()
        self._broadcast("\x1b[2J\x1b[3J\x1b[H")
        threading.Thread(target=self._pump, args=(self.proc,), name="pty", daemon=True).start()
        self.log.info("sessão do Claude aberta (pid %s)", self.proc.pid)
        self._push_status()

    def _pump(self, proc) -> None:
        while True:
            try:
                chunk = proc.read(65536)
            except EOFError:
                break
            except Exception:  # noqa: BLE001
                break
            if chunk:
                self.loop.call_soon_threadsafe(self._on_output, chunk)
        self.loop.call_soon_threadsafe(self._on_exit, proc)

    def _on_output(self, chunk: str) -> None:
        self.buffer.append(chunk)
        self._broadcast(chunk)

    def _on_exit(self, proc) -> None:
        if proc is not self.proc:
            return
        self.proc = None
        note = "\r\n\x1b[33m[sessão encerrada: tecle Enter para abrir outra]\x1b[0m\r\n"
        self.buffer.append(note)
        self._broadcast(note)
        self.log.info("sessão do Claude encerrada")
        self._push_status()

    def _broadcast(self, chunk: str) -> None:
        for viewer in list(self.viewers.values()):
            if viewer.kind != "status":
                viewer.queue.put_nowait(chunk)

    def _input(self, data: str) -> None:
        if self.proc is not None and self.proc.isalive():
            self.proc.write(data)
        elif "\r" in data:
            self._ensure_session()

    def _resize(self, cols: int, rows: int, nudge: bool = False) -> None:
        if self.proc is None or not self.proc.isalive():
            self.size = (cols, rows)
            return
        if nudge and (cols, rows) == self.size:
            # Same size: a one-column wiggle makes the TUI redraw for the new viewer.
            self.proc.setwinsize(rows, max(cols - 1, 10))
            self.loop.call_later(0.15, lambda: self.proc and self.proc.isalive() and self.proc.setwinsize(rows, cols))
        elif (cols, rows) != self.size:
            self.proc.setwinsize(rows, cols)
        self.size = (cols, rows)

    def _set_termsize(self, size: tuple[int, int]) -> None:
        self.termsize = size
        frame = CONTROL_PREFIX + json.dumps({"termsize": list(size)})
        for viewer in list(self.viewers.values()):
            if viewer.kind == "terminal":
                viewer.queue.put_nowait(frame)

    def _mcp_frame(self) -> str:
        return CONTROL_PREFIX + json.dumps({"mcp": self.mcp_status, "now": time.time()}, ensure_ascii=False)

    def _on_mcp_status(self, status: dict) -> None:
        self.mcp_status = status
        frame = self._mcp_frame()
        for viewer in list(self.viewers.values()):
            if viewer.kind == "terminal":
                viewer.queue.put_nowait(frame)

    def _push_status(self) -> None:
        status = json.dumps({"session": self.proc is not None and self.proc.isalive(),
                             "viewers": self.terminal_viewers(), "visible": self.device_visible,
                             "lessons": self.lessons_open})
        for viewer in list(self.viewers.values()):
            if viewer.kind == "status":
                viewer.queue.put_nowait(status)


# ============================================================================ window watcher
class RectMemory:
    def __init__(self) -> None:
        self.pending: list[int] | None = None
        self.since = 0.0


class Companion:
    def __init__(self, base: Path, live_class: str = LIVE_CLASS) -> None:
        self.base = base
        self.live_class = live_class
        self.w = Win32()
        self.log = logging.getLogger("claude-no-live")
        self.cfg = merged_config(read_json(base / "config.json"))
        self.hub = Hub(self.cfg, base, ensure_secret(base), self.log)
        self.live_open = False
        self.live_pid: int | None = None
        self.live_seen = 0.0
        self.live_title = ""
        self.title_since = 0.0
        self.absent_since: float | None = 0.0
        self.wt = 0
        self.wt_closing = False
        self.wt_dismissed = False
        self.launch_deadline = 0.0
        self.launch_for = 0
        self.topmost: bool | None = None
        self.device = 0
        self.device_seen = 0.0
        self.device_target: list[int] | None = None
        self.wt_lesson: list[int] | None = None
        self.memory = {"wt": RectMemory()}
        self.lesson: list[int] | None = None      # Lessons/Help panel on screen: where the terminal goes
        self.lesson_at = -1e9
        self.lesson_dirty = True
        self.live_rect: list[int] | None = None
        self.mouse_down = False
        self.lesson_content: list[int] | None = None  # the panel minus its title bar (keeps its X visible)
        self.lesson_seen = False       # panel seen since Live opened (a later absence = he closed Help)
        self.lesson_absent = 0         # detections in a row without the panel, after it was seen
        self.lesson_lost = False       # confirmed: Help was closed -> terminal off
        self.lesson_checked = False    # a detection ran after the set loaded
        self.help_attempt = -1e9
        self.wt_hidden = False
        self.hotkey: Hotkey | None = None
        self.live_iconic = False       # Live minimized: nothing to detect, the terminal goes and comes with it
        self.restored_at = -1e9        # when Live came back from minimized (it repaints first)
        self.capture_blind = False     # last capture could not tell (logged once)

    def save_config(self) -> None:
        write_json(self.base / "config.json", self.cfg)

    # ---- discovery
    def find_live(self, windows) -> tuple[int, str]:
        mine = [(h, t) for h, c, t, _ in windows if c == self.live_class]
        if not mine:
            return 0, ""
        titled = [(h, t) for h, t in mine if t]
        pool = titled or mine
        best = max(pool, key=lambda item: self.w.rect(item[0])[2] * self.w.rect(item[0])[3])
        return best

    def find_terminal(self, windows) -> int:
        for hwnd, cls, title, _ in windows:
            if cls == TERMINAL_CLASS and self.cfg["title"] in title:
                return hwnd
        return 0

    def find_device(self, windows) -> int:
        for hwnd, cls, title, pid in windows:
            if pid == self.live_pid and title == self.cfg["title"] and cls.startswith("JUCE"):
                return hwnd
        return 0

    # ---- plan B window
    def launch_wt(self, live_hwnd: int) -> None:
        python_exe = self.base / "venv" / "Scripts" / "python.exe"
        args = wt_args(self.cfg, python_exe, HERE / "attach.py")
        try:
            subprocess.Popen(args, cwd=self.cfg["cwd"], close_fds=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as error:
            self.log.error("não consegui abrir o Windows Terminal: %s", error)
            return
        self.launch_deadline = time.monotonic() + LAUNCH_TIMEOUT_SECONDS
        self.launch_for = live_hwnd
        self.log.info("plano B: set sem o device, abrindo o Windows Terminal")

    def close_wt(self) -> None:
        self.log.info("device presente: fechando o plano B (a sessão continua)")
        self.wt_closing = True
        self.w.close(self.wt)

    def remember(self, kind: str, hwnd: int, now: float) -> None:
        mem = self.memory[kind]
        if self.w.iconic_or_zoomed(hwnd):
            mem.pending = None
            return
        rect = self.w.rect(hwnd)
        monitor, _ = self.w.monitor_of(hwnd)
        key = monitor_key(kind, monitor)
        if self.cfg["rects"].get(key) == rect:
            mem.pending = None
            return
        if rect != mem.pending:
            mem.pending, mem.since = rect, now
        elif now - mem.since >= RECT_SETTLE_SECONDS:
            self.cfg["rects"][key] = rect
            self.save_config()
            mem.pending = None
            self.log.info("posição lembrada (%s): %s", key, rect)

    def refresh_lesson(self, live: int, now: float) -> None:
        """Find the Lessons panel again when it may have moved: Live resized, a click released in
        Live (dragging the panel's divider), or every few seconds. Throttled: a capture is ~60 ms."""
        rect = self.w.rect(live)
        if rect != self.live_rect:
            self.live_rect, self.lesson_dirty = rect, True
        down = self.w.lbutton_down()
        if self.mouse_down and not down and self.w.foreground()[1] == self.live_pid:
            self.lesson_dirty = True
        self.mouse_down = down
        if now - self.restored_at < LESSON_RESTORE_GRACE:
            self.lesson_dirty = True               # just back from minimized: let Live repaint
            return
        due = now - self.lesson_at >= LESSON_RECHECK_SECONDS
        if not (due or (self.lesson_dirty and now - self.lesson_at >= LESSON_MIN_INTERVAL)):
            return
        self.lesson_at, self.lesson_dirty = now, False
        shot = self.w.capture(live)
        if not shot or not capture_readable(*shot):
            # Can't tell (minimized, blank image): keep what we knew and look again soon.
            if not self.capture_blind:
                self.capture_blind = True
                self.log.info("captura do Live ilegível (%s): mantenho o terminal como está",
                              f"{shot[1]}x{shot[2]}" if shot else "falhou")
            self.lesson_dirty = True
            return
        self.capture_blind = False
        found = find_lesson_panel(*shot)
        if found:
            content_top = find_content_top(shot[0], shot[1], shot[2], found)
            lesson = [rect[0] + found[0], rect[1] + found[1], found[2], found[3]]
            content = [lesson[0], rect[1] + content_top, found[2], found[1] + found[3] - content_top]
            self.lesson_seen, self.lesson_absent = True, 0
        else:
            lesson = content = None
            if self.lesson_seen:
                self.lesson_absent += 1
                self.lesson_dirty = True               # confirm soon
                if self.lesson_absent >= 2:
                    self.lesson_lost = True
        if self.live_title:
            self.lesson_checked = True
        # The focus outline moves the edges by ~5 px; ignore that so the window does not jump.
        if not self.close_enough(lesson, self.lesson, LESSON_TOLERANCE):
            self.lesson, self.lesson_content = lesson, content
            self.log.info("painel Lessons %s", f"em {lesson}" if lesson else "fechado")
        self.hub.set_lessons(lesson is not None)

    def target_rect(self, kind: str, anchor: int) -> list[int]:
        if self.lesson_content:
            return self.lesson_content
        monitor, work = self.w.monitor_of(anchor)
        return choose_rect(self.cfg, kind, monitor, work)

    def menu_lessons(self, live: int) -> bool:
        """Help > Built-In Lessons through Live's native menu (WM_COMMAND): no focus, no keys."""
        u = self.w.user32
        u.GetMenu.restype = wintypes.HANDLE
        u.GetSubMenu.restype = wintypes.HANDLE
        u.GetSubMenu.argtypes = [wintypes.HANDLE, ctypes.c_int]
        u.GetMenuItemCount.argtypes = [wintypes.HANDLE]
        u.GetMenuStringW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, ctypes.c_int, wintypes.UINT]
        u.GetMenuItemID.argtypes = [wintypes.HANDLE, ctypes.c_int]
        u.GetMenuItemID.restype = wintypes.UINT
        menu = u.GetMenu(live)
        if not menu:
            return False

        def label(handle, index: int) -> str:
            buf = ctypes.create_unicode_buffer(128)
            u.GetMenuStringW(handle, index, buf, 128, 0x400)          # MF_BYPOSITION
            return buf.value.replace("&", "").split("\t")[0].strip().lower()

        for i in range(u.GetMenuItemCount(menu)):
            if label(menu, i) == "help":
                sub = u.GetSubMenu(menu, i)
                for j in range(u.GetMenuItemCount(sub) if sub else 0):
                    if "lessons" in label(sub, j):
                        command = u.GetMenuItemID(sub, j)
                        if command in (0, 0xFFFFFFFF):
                            return False
                        u.PostMessageW(live, 0x0111, command, 0)         # WM_COMMAND
                        return True
        return False

    def open_lessons(self, live: int) -> None:
        if self.menu_lessons(live):
            self.log.info("abrindo a Ajuda pelo menu do Live (Help > Built-In Lessons)")
        elif self.w.foreground()[0] == live:
            send_combo("alt+h")
            time.sleep(0.4)
            if self.w.foreground()[1] == self.live_pid:
                send_combo("enter")
            self.log.info("abrindo a Ajuda pelo teclado (Alt+H, Enter)")
        else:
            self.log.info("Ajuda fechada e Live não está na frente: Help > Built-In Lessons mostra o terminal")
        self.lesson_dirty = True

    def on_hotkey(self) -> None:
        if self.device:
            visible = not self.hub.device_visible
            self.hub.set_device_visible(visible)
            self.help_attempt = -1e9 if visible else self.help_attempt
            self.log.info("Ctrl+Alt+C: terminal %s", "ligado" if visible else "desligado")
        elif self.wt and not self.wt_closing:
            self.wt_hidden = not self.wt_hidden
            self.w.show(self.wt, not self.wt_hidden)
            self.log.info("Ctrl+Alt+C: plano B %s", "escondido" if self.wt_hidden else "visível")
        elif self.wt_dismissed:
            self.wt_dismissed = False
            self.log.info("Ctrl+Alt+C: reabrindo o plano B")

    @staticmethod
    def close_enough(a: list[int] | None, b: list[int] | None, tolerance: int = 3) -> bool:
        """Compare edges (left, top, right, bottom), not sizes."""
        if a is None or b is None:
            return a is b
        ea = (a[0], a[1], a[0] + a[2], a[1] + a[3])
        eb = (b[0], b[1], b[0] + b[2], b[1] + b[3])
        return all(abs(p - q) <= tolerance for p, q in zip(ea, eb))

    def manage_topmost(self) -> None:
        fg, fg_pid = self.w.foreground()
        if not fg:
            return
        want = self.live_open and wants_topmost(fg, fg_pid, self.wt, self.live_pid)
        if want != self.topmost:
            self.w.set_topmost(self.wt, want, below=None if want else fg)
            self.topmost = want

    # ---- loop
    def tick(self) -> None:
        now = time.monotonic()
        windows = self.w.top_windows()
        live, title = self.find_live(windows)
        title = title.replace("*", "")   # "Untitled*" = same set, just edited
        if live:
            self.live_seen = now
            self.live_pid = self.w.pid(live)
            if not self.live_open:
                self.live_open, self.wt_dismissed = True, False
                self.log.info("Live aberto (pid %s)", self.live_pid)
                self.hub.ensure_session()
            if title != self.live_title:
                self.live_title, self.title_since, self.wt_dismissed = title, now, False
                self.lesson_checked, self.lesson_dirty = False, True
            iconic = self.w.iconic(live)
            if iconic != self.live_iconic:
                self.live_iconic = iconic
                if iconic:
                    self.log.info("Live minimizado: o terminal sai junto e volta com ele")
                else:
                    self.restored_at, self.lesson_dirty = now, True
                    self.log.info("Live restaurado")
        elif self.live_open and now - self.live_seen > LIVE_GONE_SECONDS:
            self.live_open, self.live_title, self.live_iconic = False, "", False
            self.lesson = self.lesson_content = self.live_rect = None
            self.lesson_dirty, self.lesson_seen, self.lesson_absent = True, False, 0
            self.lesson_lost = self.lesson_checked = False
            self.log.info("Live fechado (a sessão continua)")
            if self.w.alive(self.wt):
                self.w.set_topmost(self.wt, False)
                self.topmost = False

        device = self.find_device(windows) if self.live_open else 0
        if not device and self.device and self.w.alive(self.device) and not self.w.visible(self.device):
            device = self.device                       # hidden by us: keep following it
        if live and not self.live_iconic and (self.wt or device or self.launch_deadline):
            self.refresh_lesson(live, now)

        # Ctrl+Alt+C, only while Live or the plan B window is the active app
        fg, fg_pid = self.w.foreground()
        if self.hotkey:
            self.hotkey.want(self.live_open and (fg_pid == self.live_pid or (bool(self.wt) and fg == self.wt)))
            if self.hotkey.take():
                self.on_hotkey()

        # plan B window bookkeeping
        if self.wt and not self.w.alive(self.wt):
            if not self.wt_closing and self.live_open:
                self.wt_dismissed = True
                self.log.info("plano B fechado pelo usuário; não reabre neste set")
            self.wt, self.wt_closing, self.topmost = 0, False, None
        if not self.wt:
            found = self.find_terminal(windows)
            if found:
                self.wt, self.topmost = found, None
                if self.launch_deadline:
                    self.launch_deadline = 0.0
                    rect = self.target_rect("wt", self.launch_for if self.w.alive(self.launch_for) else 0)
                    self.w.place(found, rect)
                    self.wt_lesson = self.lesson
                    self.log.info("plano B aberto em %s", rect)
        if self.launch_deadline and now > self.launch_deadline:
            self.launch_deadline = 0.0
            self.log.error("o Windows Terminal não apareceu em %.0f s", LAUNCH_TIMEOUT_SECONDS)

        # device presence and plan B decision
        present = self.hub.device_present(now)
        if present:
            self.absent_since = None
        elif self.absent_since is None:
            self.absent_since = now
        action = plan_b_action(
            live_ready_for=(now - self.title_since) if (self.live_open and self.live_title) else None,
            device_present=present,
            device_absent_for=(now - self.absent_since) if self.absent_since is not None else 0.0,
            wt_open=bool(self.wt) or bool(self.launch_deadline),
            dismissed=self.wt_dismissed)
        if action == "open":
            self.launch_wt(live)
        elif action == "close" and self.wt and not self.wt_closing:
            self.close_wt()

        if self.wt and not self.wt_closing:
            self.manage_topmost()
            if self.lesson_content and self.lesson_content != self.wt_lesson:
                self.w.place(self.wt, self.lesson_content)     # follow the Lessons panel
                self.wt_lesson = self.lesson_content
            elif not self.lesson_content:
                self.remember("wt", self.wt, now)      # free window: remember where he puts it

        # The device's window (inside Live, no title bar) lives on the Lessons panel, under its
        # title bar. Closing Help (its X) turns the terminal off; Ctrl+Alt+C or the device's
        # Terminal button turn it on again, reopening Help if needed.
        if device != self.device:
            self.device, self.device_seen, self.device_target = device, now, None
        if not self.device:
            return
        if self.live_iconic:
            # Windows hides Live's owned windows while it is minimized and shows them on restore.
            # Nothing else to decide meanwhile: above all, do not take it for "Help was closed".
            if self.w.visible(self.device):
                self.w.show(self.device, False)
            return
        show, visible, open_help = lessons_decision(
            visible=self.hub.device_visible, lesson=self.lesson is not None, lost=self.lesson_lost,
            seen=self.lesson_seen, checked=self.lesson_checked, live_front=fg_pid == self.live_pid,
            since_attempt=now - self.help_attempt)
        if self.lesson_lost:
            self.lesson_lost, self.lesson_seen = False, False
        if visible != self.hub.device_visible:
            self.hub.set_device_visible(visible)
            self.log.info("Ajuda fechada: terminal desligado (Ctrl+Alt+C ou o botão Terminal trazem de volta)")
        if open_help:
            self.help_attempt = now
            self.open_lessons(live)
        shown = self.w.visible(self.device)
        if not show:
            if shown:
                self.w.show(self.device, False)
            return
        if not shown:
            self.w.show(self.device, True)
            self.device_target = None
        # Max's "float" makes it always-on-top for the whole desktop. Make it belong to Live's main
        # window instead (above Live, behind other apps) and never keep the topmost flag: plugin
        # windows also belong to Live's main window, so the one clicked last comes in front.
        if live and self.w.owner(self.device) != live:
            self.w.set_owner(self.device, live)
            self.log.info("janela do device presa à janela do Live")
        if self.w.is_topmost(self.device):
            self.w.set_topmost(self.device, False, below=device_slot_below(fg, fg_pid, self.live_pid))
        if now - self.device_seen >= DEVICE_WINDOW_SETTLE_SECONDS:
            target = self.target_rect("device", live or self.device)
            if not self.close_enough(self.w.rect(self.device), target):
                self.w.place(self.device, target)
                if target != self.device_target:
                    self.log.info("janela do device em %s", target)
            self.device_target = target
            self.hub.set_termsize(self.w.client_logical(self.device))

    def run(self) -> int:
        if Win32.is_elevated():
            self.log.error("recusado: rodando como Administrador")
            return 2
        if not self.w.single_instance():
            self.log.info("já está rodando; saindo")
            return 0
        if not self.hub.start():
            return 1
        self.hotkey = Hotkey(self.log)
        (self.base / "companion.pid").write_text(str(os.getpid()), encoding="ascii")
        self.log.info("iniciado (pid %s)", os.getpid())
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - keep running, log the reason
                self.log.exception("erro no ciclo")
                time.sleep(2)
            time.sleep(POLL_SECONDS)


# ============================================================================ install & co.
def startup_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def user_library() -> Path:
    return Path.home() / "Documents" / "Ableton" / "User Library"


def write_shortcut(link: Path, target: Path, arguments: str, workdir: Path) -> None:
    script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:CNL_LINK); "
              "$s.TargetPath = $env:CNL_TARGET; $s.Arguments = $env:CNL_ARGS; $s.WorkingDirectory = $env:CNL_DIR; "
              "$s.Description = 'Claude no Live: sessão do Claude Code junto com o Ableton Live'; $s.Save()")
    env = dict(os.environ, CNL_LINK=str(link), CNL_TARGET=str(target), CNL_ARGS=arguments, CNL_DIR=str(workdir))
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                   check=True, env=env, capture_output=True)


def load_device_module():
    spec = importlib.util.spec_from_file_location("claude_no_live_device", HERE / "device.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cmd_install(args) -> int:
    base = base_dir()
    base.mkdir(parents=True, exist_ok=True)
    cmd_stop(args)
    app = base / "app"
    if app.exists():
        shutil.rmtree(app)
    shutil.copytree(HERE, app, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    old = base / "terminal_companion.py"   # first version (01/12, single file)
    if old.exists():
        old.unlink()
    venv = base / "venv"
    if not (venv / "Scripts" / "pythonw.exe").exists():
        subprocess.run(["uv", "venv", "--python", "3.12", str(venv)], check=True, capture_output=True)
    subprocess.run(["uv", "pip", "install", "--python", str(venv / "Scripts" / "python.exe"), *REQUIREMENTS],
                   check=True, capture_output=True)
    cfg = merged_config(read_json(base / "config.json"))
    cfg["rects"] = {k: v for k, v in cfg["rects"].items() if "@" in k}   # drop keys of the first version
    write_json(base / "config.json", cfg)
    repo = Path(args.repo).resolve()
    write_json(base / "mcp-live.json", {"mcpServers": {"AbletonMCP-dev": {
        "type": "stdio", "command": "uv", "args": ["run", "--directory", repo.as_posix(), "ableton-mcp-jj"]}}})
    prompt = base / "prompt-live.md"
    if not prompt.exists() or args.reset_prompt:
        prompt.write_text(DEFAULT_PROMPT, encoding="utf-8")
    ensure_secret(base)
    device = load_device_module()
    amxd = user_library() / APP / f"{APP}.amxd"
    device.write_amxd(amxd, device.build(secret_file=base / "secret.txt", port=cfg["port"]))
    write_shortcut(startup_dir() / SHORTCUT_NAME, venv / "Scripts" / "pythonw.exe",
                   f'-I "{app / "companion.py"}" run', base)
    print(f"instalado em {base}\ndevice: {amxd}\natalho: {startup_dir() / SHORTCUT_NAME}")
    return cmd_start(args) if args.start else 0


def cmd_start(_args) -> int:
    link = startup_dir() / SHORTCUT_NAME
    if not link.exists():
        print("não instalado: rode install primeiro", file=sys.stderr)
        return 1
    # Explorer starts it as the logged-in user, unelevated, with a clean environment.
    subprocess.run(["explorer.exe", str(link)], check=False)
    print("iniciado pelo Explorer")
    return 0


def read_pid(base: Path) -> int | None:
    try:
        return int((base / "companion.pid").read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def cmd_stop(_args) -> int:
    pid = read_pid(base_dir())
    if pid and Win32().process_alive(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=False, capture_output=True)
        print(f"parado (pid {pid}); a sessão do Claude foi encerrada junto")
    else:
        print("não estava rodando")
    return 0


def cmd_status(_args) -> int:
    base = base_dir()
    pid = read_pid(base)
    print("rodando:", bool(pid and Win32().process_alive(pid)), f"(pid {pid})" if pid else "")
    print("atalho de inicialização:", (startup_dir() / SHORTCUT_NAME).exists())
    print("device:", (user_library() / APP / f"{APP}.amxd").exists())
    log = base / "companion.log"
    if log.exists():
        print("últimas linhas do log:")
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-10:]:
            print("  " + line)
    return 0


def cmd_uninstall(args) -> int:
    cmd_stop(args)
    link = startup_dir() / SHORTCUT_NAME
    if link.exists():
        link.unlink()
        print("atalho de inicialização removido")
    print(f"mantidos: {base_dir()} e o device em {user_library() / APP} (sets que o usam continuam abrindo)")
    return 0


def cmd_run(args) -> int:
    base = base_dir()
    base.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(base / "companion.log", maxBytes=256_000, backupCount=1,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger("claude-no-live")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return Companion(base, live_class=args.live_class).run()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=APP)
    sub = parser.add_subparsers(dest="command")
    p_install = sub.add_parser("install")
    p_install.add_argument("--repo", default=str(Path.home() / "projetos" / "ableton-mcp"),
                           help="checkout do fork usado pelo AbletonMCP-dev")
    p_install.add_argument("--start", action="store_true")
    p_install.add_argument("--reset-prompt", action="store_true")
    for name in ("start", "stop", "status", "uninstall"):
        sub.add_parser(name)
    p_run = sub.add_parser("run")
    p_run.add_argument("--live-class", default=LIVE_CLASS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    commands = {"install": cmd_install, "start": cmd_start, "stop": cmd_stop, "status": cmd_status,
                "uninstall": cmd_uninstall, "run": cmd_run}
    if args.command not in commands:
        parser.print_help()
        return 2
    return commands[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
