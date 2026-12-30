"""Drive Live's Settings window with window messages (Windows only).

No mouse, no keyboard, no focus change: Settings opens through Live's native menu
(WM_COMMAND), clicks are posted to the window and the picture comes from PrintWindow.

Never use UI Automation / accessibility here: walking Live 12.2.2's accessibility tree
crashed Live (2026-12-30, assert in ``AxVariantI.h``).
"""
from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass
from typing import Optional

LIVE_CLASS = "Ableton Live Window Class"
WM_CLOSE, WM_KEYDOWN, WM_KEYUP, WM_COMMAND = 0x0010, 0x0100, 0x0101, 0x0111
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
VK_ESCAPE = 0x1B
MF_BYPOSITION = 0x400


class LiveWindowError(Exception):
    """Live's window could not be found or driven."""


@dataclass
class Picture:
    """Client area of a window, 32-bit BGRX rows from the top."""
    data: bytes
    width: int
    height: int

    def column(self, x: int) -> list[tuple[int, int, int]]:
        if not 0 <= x < self.width:
            raise LiveWindowError("the Settings window is smaller than expected")
        stride = self.width * 4
        return [tuple(self.data[y * stride + x * 4:y * stride + x * 4 + 3]) for y in range(self.height)]


class LiveWindows:
    """The windows of the one running Live."""

    def __init__(self):
        if sys.platform != "win32":
            raise LiveWindowError("this tool only works on Windows")
        from ctypes import wintypes as w
        self.w = w
        self.u = u = ctypes.WinDLL("user32")  # private copy: prototypes set here affect nobody else
        self.g = g = ctypes.WinDLL("gdi32")
        handle, cint, uint = ctypes.c_void_p, ctypes.c_int, w.UINT
        for lib, name, result, args in (
                (u, "GetMenu", handle, [handle]), (u, "GetSubMenu", handle, [handle, cint]),
                (u, "GetMenuItemCount", cint, [handle]), (u, "GetMenuItemID", uint, [handle, cint]),
                (u, "GetMenuStringW", cint, [handle, uint, w.LPWSTR, cint, uint]),
                (u, "PostMessageW", w.BOOL, [handle, uint, w.WPARAM, w.LPARAM]),
                (u, "GetWindowTextW", cint, [handle, w.LPWSTR, cint]),
                (u, "GetClassNameW", cint, [handle, w.LPWSTR, cint]),
                (u, "GetWindowThreadProcessId", w.DWORD, [handle, ctypes.POINTER(w.DWORD)]),
                (u, "GetWindowRect", w.BOOL, [handle, ctypes.POINTER(w.RECT)]),
                (u, "GetClientRect", w.BOOL, [handle, ctypes.POINTER(w.RECT)]),
                (u, "ClientToScreen", w.BOOL, [handle, ctypes.POINTER(w.POINT)]),
                (u, "IsWindowVisible", w.BOOL, [handle]), (u, "IsWindowEnabled", w.BOOL, [handle]),
                (u, "GetWindowDC", handle, [handle]), (u, "ReleaseDC", cint, [handle, handle]),
                (u, "PrintWindow", w.BOOL, [handle, handle, uint]),
                (g, "CreateCompatibleDC", handle, [handle]), (g, "DeleteDC", w.BOOL, [handle]),
                (g, "CreateCompatibleBitmap", handle, [handle, cint, cint]),
                (g, "SelectObject", handle, [handle, handle]), (g, "DeleteObject", w.BOOL, [handle]),
                (g, "GetDIBits", cint, [handle, handle, uint, uint, handle, handle, uint])):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args
        # Real pixels whatever the DPI awareness of the host process (per thread, so nothing leaks).
        try:
            set_dpi = u.SetThreadDpiAwarenessContext
            set_dpi.restype, set_dpi.argtypes = handle, [handle]
            set_dpi(handle(-4 & (2 ** (8 * ctypes.sizeof(handle)) - 1)))
        except AttributeError:
            pass

    # -- finding windows
    def _text(self, hwnd, call) -> str:
        buf = ctypes.create_unicode_buffer(512)
        call(hwnd, buf, 512)
        return buf.value

    def _live_windows(self) -> list[tuple[int, str, int]]:
        found = []

        @ctypes.WINFUNCTYPE(self.w.BOOL, ctypes.c_void_p, ctypes.c_void_p)
        def visit(hwnd, _):
            if self.u.IsWindowVisible(hwnd) and self._text(hwnd, self.u.GetClassNameW) == LIVE_CLASS:
                pid = self.w.DWORD()
                self.u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                found.append((hwnd, self._text(hwnd, self.u.GetWindowTextW), pid.value))
            return True

        self.u.EnumWindows(visit, None)
        return found

    def main(self) -> int:
        mains = [x for x in self._live_windows() if " - Ableton Live" in x[1]]
        if not mains:
            raise LiveWindowError("Live's main window was not found (Live closed, or stopped at a dialog)")
        if len(mains) > 1:
            raise LiveWindowError("more than one Live is open")
        return mains[0][0]

    def blocked(self) -> bool:
        """True when a modal dialog keeps Live's main window disabled."""
        return not self.u.IsWindowEnabled(self.main())

    def _same_process(self, title: str) -> Optional[int]:
        main = self.main()
        windows = self._live_windows()
        pid = next(p for h, _, p in windows if h == main)
        return next((h for h, t, p in windows if p == pid and t == title), None)

    def settings(self) -> Optional[int]:
        return self._same_process("Settings")

    def popup(self) -> Optional[int]:
        """An open drop-down list: a Live window without a title."""
        return self._same_process("")

    # -- acting
    def open_settings(self) -> None:
        main = self.main()
        menu = self.u.GetMenu(main)
        for i in range(self.u.GetMenuItemCount(menu) if menu else 0):
            sub = self.u.GetSubMenu(menu, i)
            for j in range(self.u.GetMenuItemCount(sub) if sub else 0):
                buf = ctypes.create_unicode_buffer(256)
                self.u.GetMenuStringW(sub, j, buf, 256, MF_BYPOSITION)
                label, _, keys = buf.value.replace("&", "").partition("\t")
                if label.rstrip(".").strip().lower() == "settings" or keys.strip().lower() == "ctrl+,":
                    self.u.PostMessageW(main, WM_COMMAND, self.u.GetMenuItemID(sub, j), 0)
                    return
        raise LiveWindowError("Settings was not found in Live's menu")

    def size(self, hwnd) -> tuple[int, int]:
        r = self.w.RECT()
        self.u.GetClientRect(hwnd, ctypes.byref(r))
        return r.right, r.bottom

    def click(self, hwnd, x: int, y: int) -> None:
        where = (int(y) & 0xFFFF) << 16 | (int(x) & 0xFFFF)
        for message, buttons in ((WM_MOUSEMOVE, 0), (WM_LBUTTONDOWN, 1), (WM_LBUTTONUP, 0)):
            self.u.PostMessageW(hwnd, message, buttons, where)
            time.sleep(0.05)

    def escape(self, hwnd) -> None:
        self.u.PostMessageW(hwnd, WM_KEYDOWN, VK_ESCAPE, 0x00010001)
        self.u.PostMessageW(hwnd, WM_KEYUP, VK_ESCAPE, 0xC0010001)

    def close(self, hwnd) -> None:
        self.u.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    def picture(self, hwnd) -> Picture:
        """What Live drew in the client area, even when other windows cover it."""
        outer, origin = self.w.RECT(), self.w.POINT(0, 0)
        self.u.GetWindowRect(hwnd, ctypes.byref(outer))
        self.u.ClientToScreen(hwnd, ctypes.byref(origin))
        full_w, full_h = outer.right - outer.left, outer.bottom - outer.top
        width, height = self.size(hwnd)
        left, top = origin.x - outer.left, origin.y - outer.top
        if min(width, height, left + 1, top + 1) <= 0:
            raise LiveWindowError("the window has no visible area")
        dc = self.u.GetWindowDC(hwnd)
        memory = self.g.CreateCompatibleDC(dc)
        bitmap = self.g.CreateCompatibleBitmap(dc, full_w, full_h)
        previous = self.g.SelectObject(memory, bitmap)
        try:
            ok = self.u.PrintWindow(hwnd, memory, 2)  # PW_RENDERFULLCONTENT
            header = (ctypes.c_uint32 * 10)(40, full_w, -full_h & 0xFFFFFFFF, 1 | 32 << 16)
            pixels = ctypes.create_string_buffer(full_w * full_h * 4)
            self.g.SelectObject(memory, previous)
            if not ok or not self.g.GetDIBits(memory, bitmap, 0, full_h, pixels, header, 0):
                raise LiveWindowError("the window could not be captured")
        finally:
            self.g.SelectObject(memory, previous)
            self.g.DeleteObject(bitmap)
            self.g.DeleteDC(memory)
            self.u.ReleaseDC(hwnd, dc)
        raw, stride = pixels.raw, full_w * 4
        rows = (raw[(top + y) * stride + left * 4:(top + y) * stride + (left + width) * 4] for y in range(height))
        return Picture(b"".join(rows), width, height)
