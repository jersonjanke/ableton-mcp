"""Read-only, offline access to Ableton Live's browser library data.

Nothing here talks to Live or needs it running, and nothing is ever written.
SQLite files are opened with ``mode=ro`` plus ``PRAGMA query_only``; XML is parsed
from a byte read. That makes every function safe while Live is open.

Sources (as found in Live 12.2 on Windows; macOS paths are the documented
equivalents and are untested):

* ``Library.cfg`` (XML) in the Live preferences folder
  (``%APPDATA%\\Ableton\\Live <version>\\Preferences``). Its ``<LabelInfos>`` holds
  one ``<LabelInfo>`` per sidebar label:

  - ``Uri="color:colors=N"`` (N = 1..7): the collections, with ``DisplayName`` and
    ``IsEnabled`` (shown in the sidebar);
  - ``Uri="view:<uuid>"`` with a JSON filter in ``Settings``: saved searches
    ("labels" created with *Add Label*);
  - ``view:X-*`` and ``query:*``: Live's built-in sidebar entries.

* ``Live-files-<n>.db`` (SQLite) in ``%LOCALAPPDATA%\\Ableton\\Live Database``: the
  browser index. ``files.colors`` is a bitmask where bit N means collection N
  (bit 0 is always set, so ``1`` means no collection) and ``files.use_count`` counts
  real loads. Plugin rows have ``file_type`` = FourCC ``'plug'`` and a ``device_id``
  such as ``device:vst3:instr:<class uid>`` or ``device:vst:audiofx:<id>?n=<name>``.
  The full-text table ``search_aggregation`` uses a tokenizer that only exists inside
  Live, so it is never queried.

* ``Live-plugins-<n>.db`` (SQLite, same folder): the result of the last plugin scan
  (``plugins`` joined to ``plugin_modules``), i.e. what Live can actually load.

The file formats are undocumented. Required tables/columns are checked first and an
unknown layout is refused with a clear error instead of being guessed at.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import struct
import sys
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

PLUGIN_FILE_TYPE = 0x706C7567  # FourCC 'plug' (1886156135)
# Bit seen in ``files.flags`` on rows that Live no longer shows (removed or moved
# plugins). Undocumented: only used to tell a stale duplicate row from the live one.
MISSING_FLAG = 0x10
COLLECTION_INDEXES = tuple(range(1, 8))
# Fixed colour of each collection slot in Live 12's sidebar.
COLLECTION_COLORS = {1: "red", 2: "orange", 3: "yellow", 4: "green", 5: "blue", 6: "purple", 7: "gray"}
TOP_USED = 10
MAX_ITEMS_LIMIT = 1000
_MAX_LISTED_PATHS = 10

_FORMATS = {"vst": "VST2", "vst3": "VST3"}
_KINDS = {"instr": "instrument", "audiofx": "effect", "midifx": "midi_effect"}
_DEVICE_TYPES = {1: "instrument", 2: "effect"}
_FILES_ARCH = {8: "VST2", 16: "VST3"}
_MODULE_ARCH = {2: "VST2", 3: "VST3"}
_FOURCC_TYPES = {
    "plug": "plugin", "wav-": "sample", "aiff": "sample", "oggv": "sample", "flac": "sample",
    "mp3-": "sample", "adv-": "device_preset", "adg-": "rack", "alc-": "clip", "agr-": "groove",
    "als-": "set", "amp-": "max_device", "vst3": "vst3_preset", "scl-": "tuning",
    "tmpl": "template", "fldr": "folder", "dfld": "folder", "lfld": "folder", "pfld": "folder",
}
_KIND_ALIASES = {
    "instrument": "instrument", "instruments": "instrument", "instr": "instrument",
    "effect": "effect", "effects": "effect", "fx": "effect", "audiofx": "effect",
    "audio_effect": "effect", "audio effect": "effect",
    "midi_effect": "midi_effect", "midi effect": "midi_effect", "midifx": "midi_effect",
}

_FILES_COLUMNS = ("file_id", "parent_id", "file_type", "name", "colors", "use_count",
                  "flags", "device_type", "device_arch", "device_id")
_PLUGINS_COLUMNS = ("plugin_id", "module_id", "dev_identifier", "name", "vendor",
                    "version", "subcategories", "enabled")
_MODULES_COLUMNS = ("module_id", "path", "arch")


class LibraryDataError(FileNotFoundError):
    """A Live library file is missing, unreadable or has an unknown layout."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def normalize(text: str | None) -> str:
    """Case- and accent-insensitive form used for every name comparison."""
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower().strip()


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text))


def _fourcc(value: int | None) -> str:
    try:
        text = struct.pack(">I", int(value or 0)).decode("ascii")
    except (struct.error, UnicodeDecodeError, ValueError):
        return str(value)
    return text if text.isprintable() else str(value)


def _collections_of(colors: int | None) -> list[int]:
    colors = int(colors or 0)
    return [index for index in COLLECTION_INDEXES if colors >> index & 1]


def device_format(device_id: str | None, arch: int | None = None) -> str:
    """'VST2'/'VST3' (or the raw family, upper-cased) from a Live device id."""
    parts = (device_id or "").split(":")
    if len(parts) > 2 and parts[0] == "device":
        return _FORMATS.get(parts[1], parts[1].upper())
    return _FILES_ARCH.get(arch or 0, "unknown")


def device_kind(device_id: str | None, device_type: int | None = None) -> str:
    """'instrument', 'effect' or 'midi_effect' from a Live device id."""
    parts = (device_id or "").split(":")
    if len(parts) > 3 and parts[0] == "device":
        return _KINDS.get(parts[2], parts[2])
    return _DEVICE_TYPES.get(device_type or 0, "unknown")


def _vst2_identity(device_id: str | None) -> str | None:
    """VST2 ids carry the plugin's unique id plus ``?n=<module name>``; strip the name."""
    if device_id and device_id.startswith("device:vst:"):
        return device_id.split("?", 1)[0]
    return None


def _check_limit(value: int, name: str, upper: int = MAX_ITEMS_LIMIT) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
        raise ValueError(f"{name} must be an integer between 1 and {upper}")
    return value


def _allocate(budget: int, sizes: list[int]) -> list[int]:
    """Split ``budget`` across lists so small ones are shown whole and big ones share."""
    quotas = [0] * len(sizes)
    remaining = budget
    order = sorted(range(len(sizes)), key=lambda i: sizes[i])
    for position, index in enumerate(order):
        share = remaining // (len(order) - position) if remaining > 0 else 0
        quotas[index] = min(sizes[index], share)
        remaining -= quotas[index]
    return quotas


# ---------------------------------------------------------------------------
# Locating files
# ---------------------------------------------------------------------------

def preferences_root() -> Path:
    """Folder holding one ``Live <version>`` folder per installed Live version."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "Ableton"
    base = os.environ.get("APPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Roaming") / "Ableton"


def database_dir() -> Path:
    """Folder holding ``Live-files-*.db`` and ``Live-plugins-*.db``."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Ableton" / "Live Database"
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "Ableton" / "Live Database"


def _library_cfg_in(version_dir: Path) -> Path | None:
    for candidate in (version_dir / "Preferences" / "Library.cfg", version_dir / "Library.cfg"):
        if candidate.is_file():
            return candidate
    return None


def list_live_versions(root: Path | str | None = None) -> list[str]:
    """Live versions (oldest first) that have a ``Library.cfg``."""
    root = Path(root) if root else preferences_root()
    versions = []
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and child.name.startswith("Live ") and _library_cfg_in(child):
                versions.append(child.name[5:])
    return sorted(versions, key=_version_key)


def find_library_cfg(live_version: str | None = None, root: Path | str | None = None) -> Path:
    """``Library.cfg`` of the newest Live version, or of ``live_version`` (e.g. "12.2.2")."""
    root = Path(root) if root else preferences_root()
    versions = list_live_versions(root)
    if live_version:
        wanted = live_version.strip()
        wanted = wanted[5:] if wanted.lower().startswith("live ") else wanted
        if wanted not in versions:
            raise LibraryDataError(
                f"No Library.cfg for Live {wanted} under {root} "
                f"(versions found: {', '.join(versions) or 'none'})")
        version = wanted
    elif versions:
        version = versions[-1]
    else:
        raise LibraryDataError(
            f"Live's Library.cfg was not found: expected {root}{os.sep}Live <version>{os.sep}"
            f"Preferences{os.sep}Library.cfg. Has Live been started on this account?")
    return _library_cfg_in(root / f"Live {version}")


def _numbered_files(folder: Path, prefix: str) -> dict[int, Path]:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)\.db$", re.IGNORECASE)
    found = {}
    if folder.is_dir():
        for child in folder.iterdir():
            match = pattern.match(child.name)
            if match and child.is_file():
                found[int(match.group(1))] = child
    return found


def find_files_db(db_version: int | str | None = None, folder: Path | str | None = None) -> Path:
    """Newest ``Live-files-<n>.db`` (highest n), or the one numbered ``db_version``."""
    folder = Path(folder) if folder else database_dir()
    found = _numbered_files(folder, "Live-files")
    if not found:
        raise LibraryDataError(
            f"Live's browser database was not found: no Live-files-<version>.db in {folder}. "
            "Live creates it on first start.")
    if db_version is None or str(db_version).strip() == "":
        return found[max(found)]
    text = str(db_version).strip()
    if not text.isdigit() or int(text) not in found:
        raise LibraryDataError(
            f"No Live-files-{text}.db in {folder} (available: {', '.join(map(str, sorted(found)))})")
    return found[int(text)]


def find_plugins_db(folder: Path | str | None = None) -> Path:
    """Newest ``Live-plugins-<n>.db`` (the plugin scan results)."""
    folder = Path(folder) if folder else database_dir()
    found = _numbered_files(folder, "Live-plugins")
    if not found:
        raise LibraryDataError(
            f"Live's plugin database was not found: no Live-plugins-<n>.db in {folder}. "
            "Enable plug-in folders in Live's settings and run a scan.")
    return found[max(found)]


# ---------------------------------------------------------------------------
# Read-only SQLite
# ---------------------------------------------------------------------------

def connect_readonly(path: Path | str) -> sqlite3.Connection:
    """Open an SQLite file strictly read-only (URI ``mode=ro`` + ``query_only``)."""
    path = Path(path)
    if not path.is_file():
        raise LibraryDataError(f"Database file not found: {path}")
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error as error:
        raise LibraryDataError(f"Could not open {path} read-only: {error}") from error
    return connection


def _require_columns(connection: sqlite3.Connection, table: str, columns: Iterable[str], path: Path) -> None:
    have = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if not have:
        raise LibraryDataError(f"{Path(path).name}: table '{table}' not found; unsupported database layout")
    missing = [column for column in columns if column not in have]
    if missing:
        raise LibraryDataError(
            f"{Path(path).name}: table '{table}' lacks columns {', '.join(missing)}; "
            "unsupported Live version, refusing to guess")


# ---------------------------------------------------------------------------
# Library.cfg labels
# ---------------------------------------------------------------------------

def _json_or_raw(text: str | None) -> Any:
    if not text or text == "DEFAULT":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def read_labels(path: Path | str) -> dict[str, Any]:
    """Collections, saved searches and built-in sidebar entries from ``Library.cfg``."""
    path = Path(path)
    if not path.is_file():
        raise LibraryDataError(f"Library.cfg not found: {path}")
    try:
        root = ET.fromstring(path.read_bytes())
    except ET.ParseError as error:
        raise LibraryDataError(f"{path} is not valid XML: {error}") from error
    collections: dict[int, dict[str, Any]] = {}
    saved: list[dict[str, Any]] = []
    builtin: list[dict[str, Any]] = []
    infos = root.find(".//LabelInfos")
    for element in (infos.findall("LabelInfo") if infos is not None else []):
        uri = element.get("Uri", "")
        name = element.get("DisplayName") or None
        visible = element.get("IsEnabled", "true").strip().lower() == "true"
        match = re.fullmatch(r"color:colors=(\d+)", uri)
        if match and int(match.group(1)) in COLLECTION_INDEXES:
            collections[int(match.group(1))] = {"name": name, "visible": visible}
        elif uri.startswith("view:") and not uri.startswith("view:X-"):
            saved.append({
                "name": name or uri, "uri": uri, "visible": visible,
                "filter": _json_or_raw(element.get("Settings")),
                "group_rule": _json_or_raw(element.get("GroupRule")),
            })
        else:
            label = name or uri.split(":", 1)[-1].removeprefix("X-")
            builtin.append({"label": label, "uri": uri, "visible": visible})
    return {"collections": collections, "saved_searches": saved, "builtin": builtin,
            "found_label_infos": infos is not None}


# ---------------------------------------------------------------------------
# Browser index (Live-files db) and plugin scan (Live-plugins db)
# ---------------------------------------------------------------------------

def read_browser_rows(files_db: Path | str) -> list[dict[str, Any]]:
    """Every plugin row plus every item that is in at least one collection."""
    files_db = Path(files_db)
    connection = connect_readonly(files_db)
    try:
        _require_columns(connection, "files", _FILES_COLUMNS, files_db)
        rows = connection.execute(
            "SELECT f.file_id, f.name, f.file_type, f.colors, f.use_count, f.flags, "
            "f.device_type, f.device_arch, f.device_id, parent.name "
            "FROM files AS f LEFT JOIN files AS parent ON parent.file_id = f.parent_id "
            "WHERE f.file_type = ? OR (f.colors & 254) != 0",
            (PLUGIN_FILE_TYPE,)).fetchall()
    except sqlite3.Error as error:
        raise LibraryDataError(f"Could not read {files_db.name}: {error}") from error
    finally:
        connection.close()
    result = []
    for file_id, name, file_type, colors, use_count, flags, device_type, arch, device_id, folder in rows:
        fourcc = _fourcc(file_type)
        row = {
            "file_id": file_id, "name": name or "", "file_type": fourcc,
            "item_type": _FOURCC_TYPES.get(fourcc, fourcc), "collections": _collections_of(colors),
            "use_count": int(use_count or 0), "flags": int(flags or 0), "folder": folder,
            "device_id": device_id or "", "is_plugin": file_type == PLUGIN_FILE_TYPE,
        }
        if row["is_plugin"]:
            row["format"] = device_format(device_id, arch)
            row["kind"] = device_kind(device_id, device_type)
        result.append(row)
    return result


def read_installed_plugins(plugins_db: Path | str) -> dict[str, Any]:
    """Plugins from Live's last scan plus modules that produced no plugin."""
    plugins_db = Path(plugins_db)
    connection = connect_readonly(plugins_db)
    try:
        _require_columns(connection, "plugins", _PLUGINS_COLUMNS, plugins_db)
        _require_columns(connection, "plugin_modules", _MODULES_COLUMNS, plugins_db)
        # Optional: "<size hex>:<mtime hex>" of the module file at scan time.
        module_columns = {row[1] for row in connection.execute("PRAGMA table_info(plugin_modules)")}
        fingerprint = "m.fingerprint" if "fingerprint" in module_columns else "NULL"
        rows = connection.execute(
            "SELECT p.plugin_id, p.dev_identifier, p.name, p.vendor, p.version, p.subcategories, "
            f"p.enabled, m.path, m.arch, {fingerprint} FROM plugins AS p "
            "LEFT JOIN plugin_modules AS m ON m.module_id = p.module_id").fetchall()
        orphans = [path for (path,) in connection.execute(
            "SELECT m.path FROM plugin_modules AS m WHERE NOT EXISTS "
            "(SELECT 1 FROM plugins AS p WHERE p.module_id = m.module_id) ORDER BY m.path")]
    except sqlite3.Error as error:
        raise LibraryDataError(f"Could not read {plugins_db.name}: {error}") from error
    finally:
        connection.close()
    plugins = []
    for plugin_id, dev_id, name, vendor, version, subcategories, enabled, path, arch, fingerprint in rows:
        fmt = device_format(dev_id) if dev_id else _MODULE_ARCH.get(arch or 0, "unknown")
        kind = device_kind(dev_id)
        if kind == "unknown" and subcategories:
            kind = "instrument" if subcategories.startswith("Instrument") else (
                "effect" if subcategories.startswith("Fx") else "unknown")
        plugins.append({
            "plugin_id": plugin_id, "dev_identifier": dev_id or "", "name": name or "",
            "vendor": vendor or "", "version": version or "", "format": fmt, "kind": kind,
            "path": path or "", "enabled": bool(enabled), "fingerprint": fingerprint or "",
        })
    return {"plugins": plugins, "modules_without_plugin": orphans}


def classify_plugin_rows(rows: list[dict[str, Any]], installed: list[dict[str, Any]] | None) -> None:
    """Mark each browser plugin row as installed or ghost (in place).

    Correspondence rule, checked against Live 12.2's data:

    1. A row matches an installed plugin when ``files.device_id`` equals
       ``plugins.dev_identifier`` exactly and that plugin is enabled in the scan.
       For VST3 the id is the class UID; for VST2 it is the unique id plus the
       module name (``?n=<dll name>``), so a renamed or copied VST2 dll is a different
       plugin for Live.
    2. Renamed products can share one id (e.g. two Arturia generations of the same
       synth); then the installed plugin with the same name as the row is preferred.
    3. When several rows share a matched id (a plugin moved to another folder), rows
       carrying ``MISSING_FLAG`` while another row for that id lacks it are stale
       duplicates.

    Everything else is a ghost: an index row Live keeps (with its collections and
    usage) but no longer shows. ``reason`` is ``not_installed``, ``disabled_in_scan``
    or ``stale_duplicate``. Name and VST2 unique id are used only as hints
    (``installed_as``), never as a match: the same name in another format (VST2 vs
    VST3) is a different browser item with its own collections.
    """
    if installed is None:
        for row in rows:
            row["status"] = "unknown"
        return
    enabled_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    disabled_ids: set[str] = set()
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_vst2: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for plugin in installed:
        if not plugin["enabled"]:
            disabled_ids.add(plugin["dev_identifier"])
            continue
        enabled_by_id[plugin["dev_identifier"]].append(plugin)
        by_name[normalize(plugin["name"])].append(plugin)
        identity = _vst2_identity(plugin["dev_identifier"])
        if identity:
            by_vst2[identity].append(plugin)
    matched_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        row.pop("plugin", None)
        row.pop("reason", None)
        row.pop("installed_as", None)
        candidates = enabled_by_id.get(row["device_id"])
        if candidates:
            same_name = [p for p in candidates if normalize(p["name"]) == normalize(row["name"])]
            row["status"] = "installed"
            row["plugin"] = (same_name or candidates)[0]
            matched_groups[row["device_id"]].append(row)
        else:
            row["status"] = "ghost"
            row["reason"] = "disabled_in_scan" if row["device_id"] in disabled_ids else "not_installed"
    for group in matched_groups.values():
        live = [row for row in group if not row["flags"] & MISSING_FLAG]
        if live and len(live) < len(group):
            for row in group:
                if row["flags"] & MISSING_FLAG:
                    row["status"] = "ghost"
                    row["reason"] = "stale_duplicate"
                    plugin = row.pop("plugin")
                    row["installed_as"] = f"{plugin['name']} ({plugin['format']})"
    for row in rows:
        if row["status"] != "ghost" or row.get("installed_as"):
            continue
        hints = by_name.get(normalize(row["name"])) or by_vst2.get(_vst2_identity(row["device_id"]) or "", [])
        if hints:
            row["installed_as"] = ", ".join(sorted({f"{p['name']} ({p['format']})" for p in hints}))


# ---------------------------------------------------------------------------
# Public reports
# ---------------------------------------------------------------------------

@dataclass
class LibrarySources:
    library_cfg: Path | None
    files_db: Path | None
    plugins_db: Path | None
    errors: dict[str, str]


def resolve_sources(*, live_version: str | None = None, db_version: int | str | None = None,
                    library_cfg: Path | str | None = None, files_db: Path | str | None = None,
                    plugins_db: Path | str | None = None) -> LibrarySources:
    """Locate the three files; a missing one becomes ``None`` plus an error message."""
    errors: dict[str, str] = {}

    def locate(key, explicit, finder):
        if explicit:
            path = Path(explicit)
            if path.is_file():
                return path
            errors[key] = f"File not found: {path}"
            return None
        try:
            return finder()
        except LibraryDataError as error:
            errors[key] = str(error)
            return None

    return LibrarySources(
        library_cfg=locate("library_cfg", library_cfg, lambda: find_library_cfg(live_version)),
        files_db=locate("files_db", files_db, lambda: find_files_db(db_version)),
        plugins_db=locate("plugins_db", plugins_db, find_plugins_db),
        errors=errors,
    )


def _source_paths(sources: LibrarySources) -> dict[str, str | None]:
    return {key: str(value) if value else None for key, value in
            (("library_cfg", sources.library_cfg), ("files_db", sources.files_db),
             ("plugins_db", sources.plugins_db))}


def _collection_names(labels: dict[str, Any] | None) -> dict[int, str]:
    """Display names; slots missing from Library.cfg get a neutral "Collection N"."""
    found = (labels or {}).get("collections", {})
    return {index: (found.get(index) or {}).get("name") or f"Collection {index}" for index in COLLECTION_INDEXES}


def _load(sources: LibrarySources, *, need_files: bool, need_plugins: bool):
    labels = installed = None
    errors = sources.errors
    if need_files and not sources.files_db:
        raise LibraryDataError(errors.get("files_db", "Live's browser database was not found"))
    if need_plugins and not sources.plugins_db:
        raise LibraryDataError(errors.get("plugins_db", "Live's plugin database was not found"))
    warnings = []
    if sources.library_cfg:
        labels = read_labels(sources.library_cfg)
        if not labels["found_label_infos"]:
            warnings.append(f"{sources.library_cfg} has no <LabelInfos>; collection names unknown")
    else:
        warnings.append("Collection names and saved searches unavailable: "
                        + errors.get("library_cfg", "Library.cfg not found"))
    if sources.plugins_db:
        installed = read_installed_plugins(sources.plugins_db)
    elif not need_plugins:
        warnings.append("Ghost detection unavailable (status 'unknown'): "
                        + errors.get("plugins_db", "plugin database not found"))
    rows = read_browser_rows(sources.files_db) if sources.files_db else None
    if rows is not None:
        classify_plugin_rows([r for r in rows if r["is_plugin"]], installed["plugins"] if installed else None)
    return labels, installed, rows, warnings


def _item_summary(row: dict[str, Any], names: dict[int, str] | None = None,
                  brief: bool = False) -> dict[str, Any]:
    if row["is_plugin"]:
        item = {"name": row["name"], "format": row["format"]}
        if not brief:
            item.update(kind=row["kind"], folder=row["folder"])
        item["use_count"] = row["use_count"]
        if row["status"] == "ghost":
            item["ghost"] = row["reason"]
            if row.get("installed_as"):
                item["installed_as"] = row["installed_as"]
    else:
        item = {"name": row["name"], "type": row["item_type"], "folder": row["folder"]}
        if row["use_count"]:
            item["use_count"] = row["use_count"]
    if names is not None and row["collections"]:
        item["collections"] = [names[index] for index in row["collections"]]
    return item


def browser_organization(include_items: bool = True, max_items: int = 200, *,
                         live_version: str | None = None, db_version: int | str | None = None,
                         library_cfg: Path | str | None = None, files_db: Path | str | None = None,
                         plugins_db: Path | str | None = None) -> dict[str, Any]:
    """Collections (with items), saved searches, real usage and ghost plugin rows."""
    max_items = _check_limit(max_items, "max_items")
    sources = resolve_sources(live_version=live_version, db_version=db_version,
                              library_cfg=library_cfg, files_db=files_db, plugins_db=plugins_db)
    labels, installed, rows, warnings = _load(sources, need_files=True, need_plugins=False)
    names = _collection_names(labels)
    label_collections = (labels or {}).get("collections", {})
    plugin_rows = [row for row in rows if row["is_plugin"]]

    def item_order(row):
        return (row.get("status") == "ghost", normalize(row["name"]), row.get("format", ""))

    members = {index: sorted((r for r in rows if index in r["collections"]), key=item_order)
               for index in COLLECTION_INDEXES}
    quotas = _allocate(max_items, [len(members[i]) for i in COLLECTION_INDEXES]) if include_items else []
    collections = []
    for position, index in enumerate(COLLECTION_INDEXES):
        group = members[index]
        entry = {
            "index": index, "color": COLLECTION_COLORS[index], "bit_value": 1 << index,
            "name": (label_collections.get(index) or {}).get("name"),
            "visible": (label_collections.get(index) or {}).get("visible") if labels else None,
            "item_count": len(group),
            "plugins": sum(1 for r in group if r["is_plugin"]),
            "ghosts": sum(1 for r in group if r.get("status") == "ghost"),
        }
        if include_items:
            entry["items"] = [_item_summary(row) for row in group[:quotas[position]]]
            if quotas[position] < len(group):
                entry["items_omitted"] = len(group) - quotas[position]
        collections.append(entry)

    ghosts = [row for row in plugin_rows if row.get("status") == "ghost"]
    ghosts.sort(key=lambda r: (not r["collections"], -r["use_count"], normalize(r["name"])))
    ghost_report: dict[str, Any] = {"count": None, "in_collections": None, "by_reason": None}
    if installed:
        ghost_report = {
            "count": len(ghosts),
            "in_collections": sum(1 for r in ghosts if r["collections"]),
            "by_reason": dict(Counter(r["reason"] for r in ghosts)),
        }
        listed = ghosts if include_items else [r for r in ghosts if r["collections"]]
        ghost_report["items"] = [_item_summary(r, names, brief=True) for r in listed[:max_items]]
        if len(listed) > max_items:
            ghost_report["items_omitted"] = len(listed) - max_items

    used = sorted((r for r in plugin_rows if r["use_count"] > 0),
                  key=lambda r: (-r["use_count"], normalize(r["name"])))[:TOP_USED]
    result: dict[str, Any] = {
        "sources": _source_paths(sources),
        "collections": collections,
        "saved_searches": (labels or {}).get("saved_searches", []),
        "sidebar_builtin": {
            "visible": [b["label"] for b in (labels or {}).get("builtin", []) if b["visible"]],
            "hidden": [b["label"] for b in (labels or {}).get("builtin", []) if not b["visible"]],
        },
        "plugins": {
            "browser_rows": len(plugin_rows),
            "installed": len([p for p in installed["plugins"] if p["enabled"]]) if installed else None,
            "rows_in_collections": sum(1 for r in plugin_rows if r["collections"]),
            "by_format": dict(Counter(r["format"] for r in plugin_rows)),
        },
        "top_used": [_item_summary(r, names) for r in used],
        "ghosts": ghost_report,
        "notes": ("Read-only snapshot. Ghosts are index rows for plugins Live no longer loads "
                  "(removed, moved or renamed); Live hides them but keeps their collections and "
                  "use_count. Collections change only in Live's browser (keys 1-7, 0 clears)."),
    }
    if warnings:
        result["warnings"] = warnings
    return result


def _parse_filter_choice(value: str, aliases: dict[str, str] | None, name: str, allowed: str) -> str | None:
    text = normalize(value)
    if not text:
        return None
    if aliases is not None:
        if text not in aliases:
            raise ValueError(f"{name} must be one of: {allowed} (got {value!r})")
        return aliases[text]
    return text


def installed_plugin_inventory(filter: str = "", arch: str = "", kind: str = "", max_items: int = 200, *,
                               db_version: int | str | None = None, live_version: str | None = None,
                               library_cfg: Path | str | None = None, files_db: Path | str | None = None,
                               plugins_db: Path | str | None = None) -> dict[str, Any]:
    """Installed plugins from Live's scan, each with real usage and collections."""
    max_items = _check_limit(max_items, "max_items")
    arch_text = normalize(arch)
    if arch_text and arch_text not in ("vst", "vst2", "vst3", "au", "au2", "au3", "auv2", "auv3"):
        raise ValueError(f"arch must be one of: vst2, vst3, au (got {arch!r})")
    wanted_format = {"vst": "VST2", "vst2": "VST2", "vst3": "VST3"}.get(arch_text, arch_text.upper())
    wanted_kind = _parse_filter_choice(kind, _KIND_ALIASES, "kind", "instrument, effect, midi_effect")
    words = normalize(filter).split()

    sources = resolve_sources(live_version=live_version, db_version=db_version,
                              library_cfg=library_cfg, files_db=files_db, plugins_db=plugins_db)
    labels, installed, rows, warnings = _load(sources, need_files=False, need_plugins=True)
    names = _collection_names(labels)
    if rows is None:
        warnings.append("Usage and collections unavailable (browser database not found)")
    usage: dict[int, list[dict[str, Any]]] = defaultdict(list)
    indexed_ids = {row["device_id"] for row in rows or [] if row["is_plugin"]}
    for row in rows or []:
        if row["is_plugin"] and row.get("status") == "installed":
            usage[row["plugin"]["plugin_id"]].append(row)

    plugins = installed["plugins"]
    by_format_names: dict[str, set[str]] = defaultdict(set)
    for plugin in plugins:
        if plugin["enabled"]:
            by_format_names[plugin["format"]].add(normalize(plugin["name"]))
    both = sorted({p["name"] for p in plugins if p["enabled"] and p["format"] == "VST2"
                   and normalize(p["name"]) in by_format_names.get("VST3", set())}, key=normalize)

    def keep(plugin):
        if wanted_format and not plugin["format"].upper().startswith(wanted_format):
            return False
        if wanted_kind and plugin["kind"] != wanted_kind:
            return False
        haystack = normalize(f"{plugin['name']} {plugin['vendor']}")
        return all(word in haystack for word in words)

    matched = [plugin for plugin in plugins if keep(plugin)]
    matched.sort(key=lambda p: (normalize(p["vendor"]) or "~", normalize(p["name"]), p["format"]))
    listed = []
    for plugin in matched[:max_items]:
        browser_rows = usage.get(plugin["plugin_id"], [])
        entry = {
            "name": plugin["name"], "vendor": plugin["vendor"], "version": plugin["version"],
            "format": plugin["format"], "kind": plugin["kind"],
            "use_count": sum(r["use_count"] for r in browser_rows) if rows is not None else None,
            "collections": [names[i] for i in sorted({i for r in browser_rows for i in r["collections"]})]
            if rows is not None else None,
            "path": plugin["path"],
        }
        if not plugin["enabled"]:
            entry["enabled"] = False
        if rows is not None and plugin["dev_identifier"] not in indexed_ids:
            entry["indexed"] = False
        listed.append(entry)

    enabled = [p for p in plugins if p["enabled"]]
    orphans = installed["modules_without_plugin"]
    result: dict[str, Any] = {
        "sources": _source_paths(sources),
        "installed": len(enabled),
        "disabled": len(plugins) - len(enabled),
        "by_format": dict(Counter(p["format"] for p in enabled)),
        "by_kind": dict(Counter(p["kind"] for p in enabled)),
        "matched": len(matched),
        "returned": len(listed),
        "truncated": len(matched) > len(listed),
        "plugins": listed,
        "same_name_in_vst2_and_vst3": both,
        "modules_without_plugin": {"count": len(orphans), "paths": orphans[:_MAX_LISTED_PATHS]},
        "notes": "Reflects Live's last plugin scan; rescan in Live after installing or moving plugins.",
    }
    if warnings:
        result["warnings"] = warnings
    return result
