"""Read-only, offline MCP tools: browser organization, plugin inventory, Arturia presets.

They read Live's library files and Arturia's preset index directly (never writing,
never contacting Live), so they work with Live open or closed.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any, Callable

from mcp.server.fastmcp.exceptions import ToolError

from . import arturia_presets, live_library

try:  # ToolAnnotations exists in every mcp release this project supports; stay tolerant.
    from mcp.types import ToolAnnotations
    _READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                 idempotentHint=True, openWorldHint=False)
except ImportError:  # pragma: no cover
    _READ_ONLY = None


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


async def _run(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> str:
    try:
        return _dumps(await asyncio.to_thread(func, *args, **kwargs))
    except (live_library.LibraryDataError, ValueError) as error:
        raise ToolError(str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise ToolError(f"Could not read Live/Arturia library files: {error}") from error


def _tool(mcp, name: str):
    if _READ_ONLY is not None:
        try:
            return mcp.tool(name=name, annotations=_READ_ONLY)
        except TypeError:  # pragma: no cover - mcp release without tool annotations
            pass
    return mcp.tool(name=name)


def register(mcp) -> None:
    @_tool(mcp, "get_browser_organization")
    async def get_browser_organization(include_items: bool = True, max_items: int = 200) -> str:
        """Read how Live's browser is organized, offline and read-only (Live may be open or closed).

        Returns the 7 collections (index 1-7, colour, name, visible, item counts and
        items with format/kind/use_count), saved searches ("labels" made with Add
        Label, with their JSON filter), built-in sidebar entries shown/hidden, the
        10 most used plugins (real use_count) and ghost plugin rows: entries for
        plugins Live no longer loads (removed, moved, renamed) that still keep
        collections/usage. Ghost reasons: not_installed, stale_duplicate,
        disabled_in_scan; installed_as names the installed equivalent if any.

        Parameters:
        - include_items: list collection members and all ghosts (False = counts, plus
          ghosts that are in a collection)
        - max_items: 1..1000, shared across collections (small ones shown whole);
          also caps the ghost list. Omitted counts are reported.

        Collections cannot be edited here (only in Live's browser).
        """
        return await _run(live_library.browser_organization, include_items=include_items, max_items=max_items)

    @_tool(mcp, "list_installed_plugins")
    async def list_installed_plugins(filter: str = "", arch: str = "", kind: str = "", max_items: int = 200) -> str:
        """List plugins from Live's last plugin scan, offline and read-only.

        Each plugin: name, vendor, version, format (VST2/VST3), kind
        (instrument/effect/midi_effect), use_count (real loads in Live), collections
        it belongs to and file path. Also: totals by format/kind, names installed as
        both VST2 and VST3, and scanned modules that produced no plugin (scan
        failures or helper DLLs). Reflects the last Rescan in Live.

        Parameters:
        - filter: words that must all appear in name or vendor (case/accent-insensitive)
        - arch: "vst2", "vst3" or "au" ("" = all)
        - kind: "instrument", "effect" or "midi_effect" ("" = all)
        - max_items: 1..1000; sorted by vendor then name
        """
        return await _run(live_library.installed_plugin_inventory, filter, arch, kind, max_items)

    @_tool(mcp, "search_arturia_presets")
    async def search_arturia_presets(text: str = "", type: str = "", character: str = "",
                                     product: str = "", limit: int = 20) -> str:
        """Search Arturia factory presets of the Arturia plugins Live can load (offline, read-only).

        Answers "which plugin and preset for a crystalline piano?". Scores: +1 per
        matched characteristic, +1 per text word in name/comment, +0.5 if featured;
        plugins ranked by their 3 best scores. Older generations shadowed by a newer
        installed one (e.g. CS-80 V3 vs V4) are skipped unless named in product.

        Parameters:
        - text: words searched in preset name and comment (any word scores)
        - type: Arturia type/subtype, e.g. "piano" (exact type, not electric piano),
          "electric piano", "organ", "strings", "pad", "bass", "lead", "brass".
          Sequences/arpeggios are left out unless a type is given.
        - character: comma-separated characteristics (Bright, Warm, Dark, 80s...) or
          Portuguese shortcuts (cristalino, quente, escuro, agressivo, vintage, etereo...)
        - product: comma-separated plugin names to restrict to (e.g. "Piano V3, Stage-73 V2")
        - limit: 1..100 presets returned (up to 5 per plugin unless one product)

        To load: open the plugin in Live and pick the preset in its own browser.
        """
        return await _run(arturia_presets.search_presets, text=text, preset_type=type,
                          character=character, product=product, limit=limit)
