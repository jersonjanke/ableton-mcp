"""MCP tools for Live's audio device: status and reconnect (see live_audio)."""
from __future__ import annotations

import asyncio

from mcp.server.fastmcp.exceptions import ToolError

from . import live_audio
from .live_window import LiveWindowError
from .tools_organize import _READ_ONLY, _dumps, _tool

try:
    from mcp.types import ToolAnnotations
    _CHANGES_LIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False)
except ImportError:  # pragma: no cover
    _CHANGES_LIVE = None


async def _run(func, *args) -> str:
    try:
        return _dumps(await asyncio.to_thread(func, *args))
    except (live_audio.LiveAudioError, LiveWindowError, OSError, ValueError) as error:
        raise ToolError(str(error)) from error


def register(mcp) -> None:
    @_tool(mcp, "get_audio_status", _READ_ONLY)
    async def get_audio_status() -> str:
        """Is Live's audio on? Device, sample rate, buffer, latency and the last audio problem.

        Read from Live's Log.txt (last start of Live); works even when Live is stopped at
        a dialog. Only reads.
        """
        return await _run(live_audio.audio_status)

    @_tool(mcp, "reconnect_audio", _CHANGES_LIVE)
    async def reconnect_audio(device: str = "", force: bool = False) -> str:
        """Turn Live's audio back on ("The audio engine is off", "No Device"), Windows + ASIO.

        Picks the device in Settings > Audio through window messages: no mouse, no keyboard,
        no focus change; Settings opens for about 3 s. Confirmed in Live's log. Does nothing
        when that device is already running. Plug-ins restart with the driver, so the set
        may get an asterisk.

        Parameters:
        - device: ASIO driver name or part of it ("Solid State"); empty = the last one used
        - force: allow switching while another device is running (the sound stops)
        """
        return await _run(live_audio.reconnect, device or None, force)
