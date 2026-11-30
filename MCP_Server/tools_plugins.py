"""MCP tools for a VST3 plugin's Configure set (``Default.appc``), offline (see plugin_config).

None of them talks to Live. Plugin code only ever runs in a short-lived child
process with a timeout; the server itself never loads a plugin DLL.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any, Callable

from mcp.server.fastmcp.exceptions import ToolError

from . import live_library, plugin_config

try:  # ToolAnnotations exists in every mcp release this project supports; stay tolerant.
    from mcp.types import ToolAnnotations
    _READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                 idempotentHint=True, openWorldHint=False)
    _WRITES_FILE = ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                   idempotentHint=True, openWorldHint=False)
except ImportError:  # pragma: no cover
    _READ_ONLY = _WRITES_FILE = None


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


async def _run(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> str:
    try:
        return _dumps(await asyncio.to_thread(func, *args, **kwargs))
    except (live_library.LibraryDataError, plugin_config.PluginConfigError,
            plugin_config.WorkerError, ValueError) as error:
        raise ToolError(str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise ToolError(f"Could not read or write plugin configuration files: {error}") from error


def _tool(mcp, name: str, annotations):
    if annotations is not None:
        try:
            return mcp.tool(name=name, annotations=annotations)
        except TypeError:  # pragma: no cover - mcp release without tool annotations
            pass
    return mcp.tool(name=name)


def register(mcp) -> None:
    @_tool(mcp, "list_plugin_parameters", _READ_ONLY)
    async def list_plugin_parameters(plugin: str, include_non_automatable: bool = False,
                                     max_items: int = 200) -> str:
        """List the parameters of an installed VST3 plugin that can be exposed with Configure.

        Works with Live closed and never touches Live. The plugin is loaded once in a
        separate, time-limited process (killed after 60 s) to read its parameter list;
        the result is cached until the plugin file changes.

        Each parameter: id (the VST3 ParamID that Default.appc stores), name, units, steps
        (0 = continuous) and duplicate_name when another parameter has the same name.
        MIDI CC helper parameters, Bypass and program-change entries are left out
        (counts in `excluded`).

        Parameters:
        - plugin: plugin name as in Live's browser (exact, then case-insensitive), or its
          class uid when the name is ambiguous. VST3 only.
        - include_non_automatable: also list parameters the plugin marks as not
          automatable/read-only/hidden (flagged configurable=false; Live cannot show them)
        - max_items: 1..1000, in the plugin's own order; `truncated` says if more exist
        """
        return await _run(plugin_config.list_plugin_parameters, plugin, include_non_automatable, max_items)

    @_tool(mcp, "get_plugin_configuration", _READ_ONLY)
    async def get_plugin_configuration(plugin: str) -> str:
        """Show a VST3 plugin's current Configure set (its Default.appc in the User Library).

        Offline and read-only; the plugin is not loaded. Returns the file path, how the
        folder was determined (verified/found/inferred), and the configured parameters in
        slot order (slot n = column n // 4, row n % 4) with their VST3 ids and names.
        exists=false means new instances show no configured knobs.

        Parameters:
        - plugin: plugin name as in Live's browser, or its class uid. VST3 only.
        """
        return await _run(plugin_config.get_plugin_configuration, plugin)

    @_tool(mcp, "configure_plugin", _WRITES_FILE)
    async def configure_plugin(plugin: str, parameters: list[int | str], dry_run: bool = True,
                               target_root: str = "") -> str:
        """Set which parameters a VST3 plugin exposes in Live (Configure), by writing its Default.appc.

        DRY RUN BY DEFAULT: with dry_run=true (the default) nothing is written; the result
        shows the file path, the new slot layout and the diff against the current file
        (added, removed, order_changed). Call again with dry_run=false to write it. The
        previous file is kept as Default.appc.bak-YYYYMMDD-HHMMSS and the new one is written
        atomically. Live does not need to be closed, but only NEW instances of the plugin
        pick the configuration up; devices already in a set keep theirs.

        Parameters:
        - plugin: plugin name as in Live's browser, or its class uid. VST3 only (VST2 is refused).
        - parameters: 1..128 VST3 parameter ids (int) or names (str), in slot order (4 per
          column). Get them from list_plugin_parameters. A name shared by several parameters
          is refused: pass its id.
        - dry_run: true = preview only (default); false = write the file
        - target_root: for tests only: write under this folder instead of the User Library
          (same Defaults\\Plug-In Configurations\\VST3s\\<vendor>\\<plugin> layout)
        """
        return await _run(plugin_config.configure_plugin, plugin, parameters, dry_run,
                          target_root=target_root or None)
