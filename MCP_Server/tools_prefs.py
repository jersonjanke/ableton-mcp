"""Offline, read-only MCP tool over Live's Preferences.cfg (see live_prefs)."""
import asyncio

from mcp.server.fastmcp.exceptions import ToolError

from . import live_prefs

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
    "Live rewrites this file when it quits, so values reflect the last clean shutdown."
)


def register(mcp):
    @mcp.tool(name="get_live_preferences", description=DESCRIPTION)
    async def get_live_preferences(filter: str = "", max_items: int = 200, version: str = "") -> str:
        try:
            result = await asyncio.to_thread(
                live_prefs.query_preferences, filter, max_items, version or None)
        except (OSError, ValueError) as error:
            raise ToolError(str(error)) from error
        return live_prefs.dumps(result)

    return get_live_preferences
