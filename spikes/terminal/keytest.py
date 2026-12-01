"""Spike helper: click into a terminal view and press a list of keys, logging what was sent.

Everything happens in one process (between separate commands the Claude terminal
comes back to the foreground). Keys go through SendInput with real scan codes, so
Chromium (jweb) sees proper KeyboardEvent.code values, like a physical keyboard.

Usage (coordinates in real screen pixels; the process is DPI aware):
  python -I keytest.py --label painel-offscreen --click 900 1700 --keys a b space tab ...
  python -I keytest.py --label janela-offscreen --window "janela-offscreen" --click 1500 900 --keys ...
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import time
from ctypes import wintypes
from pathlib import Path

ctypes.windll.shcore.SetProcessDpiAwareness(2)
user32 = ctypes.windll.user32

VK = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20,
      "back": 0x08, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "home": 0x24, "end": 0x23,
      "del": 0x2E}
EXTENDED = {0x26, 0x28, 0x25, 0x27, 0x24, 0x23, 0x2E}
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x1, 0x2
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x2, 0x4


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def vk_of(name: str) -> int:
    if name in VK:
        return VK[name]
    if len(name) == 1:
        return user32.VkKeyScanW(ord(name)) & 0xFF
    raise ValueError(name)


def send_vk(vk: int, up: bool) -> None:
    scan = user32.MapVirtualKeyW(vk, 0)
    flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0)
    inp = INPUT(type=1)
    inp.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def press(combo: str) -> None:
    vks = [vk_of(k) for k in combo.lower().split("+")]
    for vk in vks:
        send_vk(vk, False)
        time.sleep(0.03)
    for vk in reversed(vks):
        send_vk(vk, True)
        time.sleep(0.03)


def click(x: int, y: int) -> None:
    user32.SetCursorPos(x, y)
    time.sleep(0.05)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.05)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def window_text(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def find_window(substr: str):
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and substr.lower() in window_text(hwnd).lower():
            found.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return found[0] if found else None


def bring_to_front(hwnd) -> None:
    # Same trick as ui.py: a tap on Alt lets SetForegroundWindow succeed.
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.ShowWindow(hwnd, 5)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.4)


def foreground() -> dict:
    hwnd = user32.GetForegroundWindow()
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {"title": window_text(hwnd)[:80], "class": class_name(hwnd), "pid": pid.value}


def main() -> None:
    default = Path(os.environ.get("LOCALAPPDATA", ".")) / "ableton-mcp-jj" / "terminal-spike" / "sent.jsonl"
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--click", type=int, nargs=2, required=True, metavar=("X", "Y"))
    parser.add_argument("--window", help="title substring of the window to bring forward (default: Live)")
    parser.add_argument("--keys", nargs="+", required=True)
    parser.add_argument("--gap", type=float, default=0.9)
    parser.add_argument("--out", type=Path, default=default)
    args = parser.parse_args()

    hwnd = find_window(args.window or "Ableton Live 12")
    if hwnd is None:
        raise SystemExit(f"janela não encontrada: {args.window or 'Ableton Live 12'}")
    bring_to_front(hwnd)
    click(*args.click)
    time.sleep(0.6)
    with args.out.open("a", encoding="utf-8") as fh:
        start = {"ts": round(time.time(), 3), "label": args.label, "ev": "start", "fg": foreground(),
                 "click": args.click}
        fh.write(json.dumps(start, ensure_ascii=False) + "\n")
        print(json.dumps(start, ensure_ascii=False), flush=True)
        for combo in args.keys:
            ts = round(time.time(), 3)
            press(combo)
            fh.write(json.dumps({"ts": ts, "label": args.label, "ev": "sent", "key": combo,
                                 "fg": foreground()["title"]}, ensure_ascii=False) + "\n")
            fh.flush()
            time.sleep(args.gap)
        end = {"ts": round(time.time(), 3), "label": args.label, "ev": "end", "fg": foreground()}
        fh.write(json.dumps(end, ensure_ascii=False) + "\n")
        print(json.dumps(end, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
