"""MCP tools that organize Live's browser offline: collections and saved-search labels.

They edit ``Library.cfg``, the ``Live-files`` db and the per-plugin ``.xmp`` sidecars
(User Library/Ableton Folder Info) directly (see ``browser_writer``), never talking to
Live. Writes only happen with Live closed and dry_run=false, after a verified backup;
planning and dry runs never write.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from typing import Any, Callable, Union

from mcp.server.fastmcp.exceptions import ToolError

from . import browser_writer, live_library

try:  # ToolAnnotations exists in every mcp release this project supports; stay tolerant.
    from mcp.types import ToolAnnotations
    _READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                 idempotentHint=True, openWorldHint=False)
    _WRITES_FILES = ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                    idempotentHint=False, openWorldHint=False)
except ImportError:  # pragma: no cover
    _READ_ONLY = _WRITES_FILES = None

_SPEC_HELP = """
spec: {"collections": {"<name or index 1-7>": {"set": [items], "add": [items],
         "remove": [items], "rename": "New name", "visible": true}},
       "clear_ghosts": true}
- A list instead of the object means "set". "set" governs installed plugins only
  (samples/presets and ghost rows already in the collection stay).
- items: exact plugin name (case/accent-insensitive), wildcard "Archetype*",
  "Name (VST2)", {"name": ..., "format": "VST3", "kind": "effect"},
  {"file_id": n} or {"top_by_use": 8} (most loaded installed plugins).
- Only INSTALLED plugins are ever selected, never ghosts. A name installed as VST2
  and VST3 picks the VST3 (with a warning); other duplicates are refused. "remove"
  takes every format of the name.
- clear_ghosts: clears the collection bits of ghost rows (plugins Live no longer
  loads) and deletes their .xmp sidecars (backed up); the rows themselves are kept.
- .xmp sidecars: Live also keeps each plugin's collections in
  <User Library>/Ableton Folder Info/12/<uuid>.xmp and re-applies them when it starts,
  so they change together with the db. An empty bag deletes the file (what Live itself
  does). A plugin without a .xmp is changed in the db only (sidecar "none", with a
  warning: Live kept such an addition in one test). Two .xmp files for the same
  plugin are refused.
"""


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


async def _run(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> str:
    try:
        return _dumps(await asyncio.to_thread(func, *args, **kwargs))
    except (live_library.LibraryDataError, browser_writer.BrowserWriteError, ValueError) as error:
        raise ToolError(str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise ToolError(f"Could not read or write Live's browser files: {error}") from error


def _tool(mcp, name: str, annotations, extra_help: str = ""):
    """Register with the function's docstring (plus ``extra_help``) as the description."""
    def decorate(func):
        description = inspect.cleandoc(func.__doc__ or "") + ("\n" + extra_help if extra_help else "")
        if annotations is not None:
            try:
                return mcp.tool(name=name, description=description, annotations=annotations)(func)
            except TypeError:  # pragma: no cover - mcp release without tool annotations
                pass
        return mcp.tool(name=name, description=description)(func)
    return decorate


def _organize(spec: Any, dry_run: bool) -> dict[str, Any]:
    plan = browser_writer.plan_organization(spec)
    if dry_run and not plan["ok"]:
        return {"dry_run": True, "applied": False, "plan": plan,
                "note": "The plan has errors; fix the spec. Nothing written."}
    return browser_writer.apply_organization(plan, dry_run=dry_run)


def register(mcp) -> None:
    @_tool(mcp, "plan_plugin_organization", _READ_ONLY, _SPEC_HELP)
    async def plan_plugin_organization(spec: Union[dict[str, Any], str]) -> str:
        """Simulate organizing Live's browser collections in bulk. Read-only: never writes.

        Shows, per collection, what enters, leaves and stays, renames, visibility
        changes, ghost rows cleared and item counts before/after, plus errors and
        warnings (ambiguous or unknown names). Each changed row also shows its .xmp
        sidecar (file, bag before/after, and whether it is updated, deleted or absent),
        and "sidecars" compares every installed plugin's .xmp with the db. Live may be
        open. To apply, use organize_plugins:
        it only applies with Live closed; dry_run is the default.
        """
        return await _run(browser_writer.plan_organization, spec)

    @_tool(mcp, "organize_plugins", _WRITES_FILES, _SPEC_HELP)
    async def organize_plugins(spec: Union[dict[str, Any], str], dry_run: bool = True) -> str:
        """Organize Live's browser collections in bulk (.xmp sidecars + Live-files db + Library.cfg).

        Only applies with Live closed; dry_run is the default. With dry_run=true
        (default) nothing is written: the result is the plan (as in
        plan_plugin_organization) plus the Live processes running now. With
        dry_run=false and Live (and Ableton Index) closed: the spec is planned again and
        must give the same changes; the db, Library.cfg and every .xmp that changes are
        backed up to %LOCALAPPDATA%\\ableton-mcp-jj\\backups\\organizar-<date> (one
        manifest with SHA-256); then the .xmp sidecars are written first (atomic, only
        the bag lines change, an empty bag deletes the file), then the db (one SQLite
        transaction) and Library.cfg (atomic), and everything is read back. Rows without
        a .xmp are reported with sidecar "none". Undo with restore_browser_backup.
        """
        return await _run(_organize, spec, dry_run)

    @_tool(mcp, "create_browser_label", _WRITES_FILES)
    async def create_browser_label(name: str, creator: str, dry_run: bool = True) -> str:
        """Create a saved-search label in Live's browser sidebar listing one creator's items.

        Only applies with Live closed; dry_run is the default. Copies the format of a
        label made with "Add Label" (e.g. "Arturia"): devices, presets and plugins whose
        Creator is `creator`, in every format, including what is installed later.
        dry_run=true (default) shows the exact Library.cfg line and how many installed
        plugins match now; dry_run=false (Live closed) backs up Library.cfg and inserts
        the line after the last saved search, changing nothing else.

        Parameters:
        - name: label name shown in the sidebar (must not clash with another label/collection)
        - creator: plugin vendor exactly as Live shows it (e.g. "Neural DSP", "FabFilter")
        - dry_run: true = preview only (default); false = write (Live closed)
        """
        return await _run(browser_writer.create_label, name, creator, dry_run)

    @_tool(mcp, "restore_browser_backup", _WRITES_FILES)
    async def restore_browser_backup(path: str, dry_run: bool = True) -> str:
        """Restore Live's browser files from a backup made by organize_plugins or create_browser_label.

        Only applies with Live closed; dry_run is the default. dry_run=true lists what
        would be restored (and whether each file differs from the backup); dry_run=false
        verifies every copy against manifest.json, backs up the current files first and
        puts the backup back (the db's -wal/-shm journal is reset with it; .xmp
        sidecars that were deleted are recreated).

        Parameters:
        - path: a backup folder under %LOCALAPPDATA%\\ableton-mcp-jj\\backups
          (e.g. ...\\organizar-20261130-120000)
        - dry_run: true = preview only (default); false = restore (Live closed)
        """
        return await _run(browser_writer.restore_backup, path, dry_run)
