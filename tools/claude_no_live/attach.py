"""Claude no Live, plan B: show the global session inside Windows Terminal.

The companion opens this in a Windows Terminal tab when the current Live set has no
"Claude no Live" device. It is only a viewer: closing the window does not end the session.
Keys are passed through raw (Ctrl+C, arrows, Esc...), output is written as is, and the
console size is reported so the session follows this window while it is the one in use.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
import threading
from ctypes import wintypes
from pathlib import Path

import aiohttp

k32 = ctypes.windll.kernel32
ENABLE_PROCESSED_INPUT, ENABLE_LINE_INPUT, ENABLE_ECHO_INPUT = 0x1, 0x2, 0x4
ENABLE_WINDOW_INPUT, ENABLE_MOUSE_INPUT, ENABLE_QUICK_EDIT_MODE = 0x8, 0x10, 0x40
ENABLE_EXTENDED_FLAGS, ENABLE_VIRTUAL_TERMINAL_INPUT = 0x80, 0x200
ENABLE_PROCESSED_OUTPUT, ENABLE_WRAP_AT_EOL_OUTPUT = 0x1, 0x2
ENABLE_VIRTUAL_TERMINAL_PROCESSING, DISABLE_NEWLINE_AUTO_RETURN = 0x4, 0x8


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class SMALL_RECT(ctypes.Structure):
    _fields_ = [("Left", ctypes.c_short), ("Top", ctypes.c_short), ("Right", ctypes.c_short), ("Bottom", ctypes.c_short)]


class CSBI(ctypes.Structure):
    _fields_ = [("dwSize", COORD), ("dwCursorPosition", COORD), ("wAttributes", wintypes.WORD),
                ("srWindow", SMALL_RECT), ("dwMaximumWindowSize", COORD)]


class Console:
    def __init__(self) -> None:
        self.h_in = k32.GetStdHandle(-10)
        self.h_out = k32.GetStdHandle(-11)
        self.saved_in, self.saved_out = wintypes.DWORD(), wintypes.DWORD()
        k32.GetConsoleMode(self.h_in, ctypes.byref(self.saved_in))
        k32.GetConsoleMode(self.h_out, ctypes.byref(self.saved_out))
        self.saved_cp, self.saved_out_cp = k32.GetConsoleCP(), k32.GetConsoleOutputCP()

    def raw(self) -> None:
        k32.SetConsoleCP(65001)
        k32.SetConsoleOutputCP(65001)
        mode_in = (self.saved_in.value | ENABLE_VIRTUAL_TERMINAL_INPUT | ENABLE_WINDOW_INPUT | ENABLE_EXTENDED_FLAGS) & ~(
            ENABLE_PROCESSED_INPUT | ENABLE_LINE_INPUT | ENABLE_ECHO_INPUT | ENABLE_QUICK_EDIT_MODE | ENABLE_MOUSE_INPUT)
        k32.SetConsoleMode(self.h_in, mode_in)
        k32.SetConsoleMode(self.h_out, ENABLE_PROCESSED_OUTPUT | ENABLE_WRAP_AT_EOL_OUTPUT
                           | ENABLE_VIRTUAL_TERMINAL_PROCESSING | DISABLE_NEWLINE_AUTO_RETURN)

    def restore(self) -> None:
        k32.SetConsoleMode(self.h_in, self.saved_in.value)
        k32.SetConsoleMode(self.h_out, self.saved_out.value)
        k32.SetConsoleCP(self.saved_cp)
        k32.SetConsoleOutputCP(self.saved_out_cp)

    def size(self) -> tuple[int, int]:
        info = CSBI()
        k32.GetConsoleScreenBufferInfo(self.h_out, ctypes.byref(info))
        w = info.srWindow
        return w.Right - w.Left + 1, w.Bottom - w.Top + 1

    def write(self, text: str) -> None:
        data = text.encode("utf-16-le", "surrogatepass")
        written = wintypes.DWORD()
        for start in range(0, len(data), 32768):
            part = data[start:start + 32768]
            buf = ctypes.create_string_buffer(part, len(part))
            k32.WriteConsoleW(self.h_out, buf, len(part) // 2, ctypes.byref(written), None)

    def reader(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        buf = ctypes.create_unicode_buffer(4096)
        count = wintypes.DWORD()
        while True:
            if not k32.ReadConsoleW(self.h_in, buf, 4096, ctypes.byref(count), None):
                return
            if count.value:
                loop.call_soon_threadsafe(queue.put_nowait, buf[:count.value])


async def session(ws, console: Console, keys: asyncio.Queue) -> None:
    async def pump_out():
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT and not msg.data.startswith("\x00"):
                console.write(msg.data)

    async def pump_in():
        while True:
            data = await keys.get()
            await ws.send_str(json.dumps({"t": "i", "d": data}))

    async def watch_size():
        last = None
        while True:
            size = console.size()
            if size != last:
                last = size
                await ws.send_str(json.dumps({"t": "r", "c": size[0], "r": size[1]}))
            await asyncio.sleep(0.2)

    tasks = [asyncio.ensure_future(t()) for t in (pump_out, pump_in, watch_size)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()


async def run(console: Console, url: str) -> None:
    loop = asyncio.get_running_loop()
    keys: asyncio.Queue = asyncio.Queue()
    threading.Thread(target=console.reader, args=(loop, keys), daemon=True).start()
    while True:
        try:
            async with aiohttp.ClientSession() as http, http.ws_connect(url, heartbeat=20) as ws:
                while not keys.empty():
                    keys.get_nowait()   # keys typed while offline are dropped
                console.write("\x1bc")
                await session(ws, console, keys)
        except (aiohttp.ClientError, OSError):
            pass
        console.write("\r\n\x1b[33m[Claude no Live: sem conexão com o programa de fundo; tentando de novo...]\x1b[0m\r\n")
        await asyncio.sleep(2)


def main() -> int:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ableton-mcp-jj" / "terminal"
    try:
        cfg = json.loads((base / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    secret = (base / "secret.txt").read_text(encoding="ascii").strip()
    url = f"http://127.0.0.1:{int(cfg.get('port', 9879))}/ws?k={secret}&kind=attach"
    console = Console()
    console.raw()
    try:
        asyncio.run(run(console, url))
    except KeyboardInterrupt:
        pass
    finally:
        console.restore()
    return 0


if __name__ == "__main__":
    sys.exit(main())
