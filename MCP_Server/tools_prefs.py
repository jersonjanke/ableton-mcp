"""Offline MCP tools over Live's Preferences.cfg (see live_prefs and prefs_writer)."""
import asyncio
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from . import browser_writer, live_prefs, prefs_writer

DESCRIPTION = (
    "Read Ableton Live 12 preferences offline (Live may be closed; nothing is written and "
    "Live is never contacted). Decodes %APPDATA%\\Ableton\\Live 12.*\\Preferences\\Preferences.cfg "
    "(newest version unless `version`, e.g. '12.2.2' or '12.1', is given) into dotted paths, e.g. "
    "PreferenceMembers.SongPrefData.ExclusiveArm, SongAgent.MidiIO.Preferences.InDevicePrefs[3].TrackOnOff, "
    "SongAgent.AudioInOut.LastUsedArchitectureName, ThemeSettings.ThemeFileName, GuiScalingFactor. "
    "`filter`: case-insensitive substring or glob (*, ?) over paths; '|' separates alternatives; a "
    "leading '=' matches string values instead (e.g. '=Launchkey'). Empty filter lists every leaf plus "
    "a per-section count. `max_items` 1..2000 caps returned leaves (total_matches/truncated tell the rest). "
    "Enums are raw integers. Credentials and sensitive-looking fields are masked as '***'. "
    "Live rewrites this file when it quits and when its Settings window closes."
)

SET_DESCRIPTION = """Change Live preferences in Preferences.cfg. Only applies with Live closed; dry_run is the default.

changes: {"<path as in get_live_preferences>": value}, up to 64. dry_run=true shows from/to and writes
nothing (Live may be open). dry_run=false, with Live and Ableton Index closed: backs up the file to
%LOCALAPPDATA%\\ableton-mcp-jj\\backups\\preferencias-<date>, writes atomically and reads it back.
Refuses a Live version whose format it does not know. Undo with restore_live_preferences.
MIDI port indexes change between files: read them first (the result shows the port name).
Audio device: use reconnect_audio. Only these can be written:
""" + prefs_writer.ALLOWED_HELP

RESTORE_DESCRIPTION = """Put back the whole Preferences.cfg of a backup made by set_live_preferences.

Only applies with Live closed; dry_run is the default. Everything changed in Live's preferences since
that backup is lost (the current file is backed up first).
backup_dir: a "preferencias-<date>" folder, as returned in backup_dir."""


async def _write(func, *args) -> str:
    try:
        return live_prefs.dumps(await asyncio.to_thread(func, *args))
    except (prefs_writer.PrefsWriteError, browser_writer.BrowserWriteError, OSError, ValueError) as error:
        raise ToolError(str(error)) from error


def register(mcp):
    @mcp.tool(name="get_live_preferences", description=DESCRIPTION)
    async def get_live_preferences(filter: str = "", max_items: int = 200, version: str = "") -> str:
        try:
            result = await asyncio.to_thread(
                live_prefs.query_preferences, filter, max_items, version or None)
        except (OSError, ValueError) as error:
            raise ToolError(str(error)) from error
        return live_prefs.dumps(result)

    @mcp.tool(name="set_live_preferences", description=SET_DESCRIPTION)
    async def set_live_preferences(changes: dict[str, Any], dry_run: bool = True, version: str = "") -> str:
        return await _write(prefs_writer.set_preferences, changes, dry_run, version or None)

    @mcp.tool(name="restore_live_preferences", description=RESTORE_DESCRIPTION)
    async def restore_live_preferences(backup_dir: str, dry_run: bool = True) -> str:
        return await _write(prefs_writer.restore_preferences, backup_dir, dry_run)

    return get_live_preferences
