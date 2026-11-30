"""Write Live's browser organization offline: collections (3C.3) and saved-search labels (3C.4).

Live keeps the browser sidebar in two files (``live_library`` is the read side):

* ``Library.cfg`` (XML): one ``<LabelInfo>`` per sidebar entry. Collections are
  ``Uri="color:colors=N"`` (name in ``DisplayName``, shown when ``IsEnabled="true"``);
  saved searches ("labels") are ``Uri="view:<uuid>"`` with a JSON filter in ``Settings``.
* ``Live-files-<n>.db`` (SQLite): ``files.colors`` is a bitmask where bit N means
  collection N (bit 0 is always set, so ``1`` = no collection). The ``files`` table has
  no triggers, and the full-text table ``search_aggregation`` (a tokenizer that only
  exists inside Live) is never touched: changing ``files.colors`` does not reach it.

A write experiment on Live 12.2.2 (Live closed) showed Live keeps both kinds of change:
a collection renamed in ``Library.cfg`` and a plugin added to a collection in the db.

Safety model
------------
* Planning is pure: files are only read (SQLite in ``mode=ro``).
* Every write is refused while Live or its indexer (``Ableton Index.exe``) is running.
  The check fails closed: if the process list cannot be read, the write is refused.
* Before writing, the files about to change are copied to
  ``%LOCALAPPDATA%\\ableton-mcp-jj\\backups\\organizar-<stamp>\\`` together with a
  ``manifest.json`` of SHA-256 hashes, and every copy is verified.
* ``Library.cfg`` is edited as bytes: only the attribute values (or the single line) that
  change are touched, so encoding, line endings and every other byte stay identical.
  The result is checked with an XML parser and written atomically.
* The database is changed in one SQLite transaction. Each UPDATE is guarded by the
  colours seen when planning, so a row that changed in the meantime aborts everything.
* A failure after the backup restores it automatically.
"""
from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import live_library as lib
from .live_library import LibraryDataError, normalize

COLLECTION_MASK = sum(1 << index for index in lib.COLLECTION_INDEXES)  # bits 1..7 = 0xFE
MAX_TOP_BY_USE = 100
MAX_NAME_LENGTH = 100
MAX_LISTED = 200
BACKUP_PREFIX = "organizar"
MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 1
_TMP_SUFFIX = ".mcp-tmp"

LIVE_IMAGE = "Ableton Live 12 Suite.exe"
# Live itself (any edition) and its indexer, which writes the Live-files db.
_BLOCKING_IMAGE = re.compile(r"^(?:ableton live \d+\b.*|ableton index)\.exe$", re.IGNORECASE)

# Saved-search format of a label made with "Add Label" in Live 12.2 (the user's
# "Arturia" label). New labels copy it, changing only the values.
LABEL_KINDS = ("device", "preset", "plugin")
LABEL_ARCHS = ("vst2", "vst3", "au2", "au3")
LABEL_GROUP_RULE = {"group": [{"keyword": "Creator", "incl-not-matching": "groups"}],
                    "sort": {"weight": "standard"}}

_KIND_ALIASES = {"instrument": "instrument", "instr": "instrument", "effect": "effect",
                 "audiofx": "effect", "fx": "effect", "midi_effect": "midi_effect",
                 "midifx": "midi_effect"}

LiveCheck = Callable[[], Iterable[str]]


class BrowserWriteError(Exception):
    """A write was refused or failed (files are left as they were, or restored)."""


class LiveRunningError(BrowserWriteError):
    """Live (or its indexer) is running, so its files must not be written."""


# ---------------------------------------------------------------------------
# Live process check
# ---------------------------------------------------------------------------

def running_live_processes() -> list[str]:
    """Running processes that may write Live's browser files; fails closed.

    Windows: ``tasklist``. Anything that prevents reading the process list returns a
    pseudo entry ("unknown: ..."), which callers treat as "Live may be running".
    """
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                errors="replace", timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as error:
            return [f"unknown: tasklist failed ({error})"]
        images = re.findall(r'^"([^"]*)"', result.stdout or "", re.MULTILINE)
        if result.returncode != 0 or not images:
            return ["unknown: tasklist returned no process list"]
        return sorted({name for name in images if _BLOCKING_IMAGE.match(name.strip())})
    try:  # macOS (untested): Live and its indexer
        result = subprocess.run(["pgrep", "-fl", "Ableton Live|Ableton Index"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return [f"unknown: pgrep failed ({error})"]
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        return ["unknown: pgrep failed"]
    return sorted({line.split(None, 1)[-1] for line in result.stdout.splitlines() if line.strip()}) or [
        "Ableton Live"]


def _running(live_check: LiveCheck | None) -> list[str]:
    return [str(name) for name in (live_check or running_live_processes)()]


def ensure_live_closed(live_check: LiveCheck | None = None) -> None:
    running = _running(live_check)
    if running:
        raise LiveRunningError(
            "Refused: Live must be closed to write its browser files (running: "
            + ", ".join(running) + "). Close Live, wait for Ableton Index to exit, then try again.")


# ---------------------------------------------------------------------------
# Files: hashing, atomic write, backup and restore
# ---------------------------------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def backup_root() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "ableton-mcp-jj" / "backups"


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    """Write ``data`` to a sibling temp file, fsync, then replace ``path`` in one step."""
    path = Path(path)
    tmp = path.with_name(path.name + _TMP_SUFFIX)
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
    if path.read_bytes() != data:
        raise BrowserWriteError(f"{path} does not read back as written")


def _wal(db: Path) -> Path:
    return db.with_name(db.name + "-wal")


def _shm(db: Path) -> Path:
    return db.with_name(db.name + "-shm")


def create_backup(files: Iterable[Path | str], operation: str, *, root: Path | str | None = None,
                  now: datetime.datetime | None = None) -> Path:
    """Copy ``files`` into a new ``organizar-<stamp>`` folder with a verified manifest.

    Missing files are recorded as ``absent`` (a restore deletes them again).
    """
    root = Path(root) if root else backup_root()
    now = now or datetime.datetime.now()
    base = f"{BACKUP_PREFIX}-{now:%Y%m%d-%H%M%S}"
    folder, suffix = root / base, 2
    while folder.exists():
        folder, suffix = root / f"{base}-{suffix}", suffix + 1
    folder.mkdir(parents=True)
    try:
        entries, seen = [], set()
        for path in map(Path, files):
            if path.name.lower() in seen:
                raise BrowserWriteError(f"two files named {path.name} in one backup")
            seen.add(path.name.lower())
            if not path.exists():
                entries.append({"name": path.name, "original": str(path), "absent": True})
                continue
            data = path.read_bytes()
            digest = _sha256(data)
            copy = folder / path.name
            copy.write_bytes(data)
            shutil.copystat(path, copy)
            if _sha256(copy.read_bytes()) != digest:
                raise BrowserWriteError(f"backup copy of {path.name} does not match the original")
            if _sha256(path.read_bytes()) != digest:
                raise BrowserWriteError(f"{path} changed while it was being backed up")
            entries.append({"name": path.name, "original": str(path), "sha256": digest, "size": len(data)})
        manifest = {"format": MANIFEST_FORMAT, "tool": "ableton-mcp-jj browser_writer",
                    "operation": operation, "created": now.isoformat(timespec="seconds"),
                    "files": entries}
        (folder / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8")) != manifest:
            raise BrowserWriteError("backup manifest does not read back as written")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder


_RESTORABLE_DB = re.compile(r"^Live-files-\d+\.db(?:-wal)?$", re.IGNORECASE)


def _restore_target(entry: Any) -> Path:
    """Where a manifest entry goes back to; only Live's own browser files are allowed."""
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) \
            or not isinstance(entry.get("original"), str):
        raise BrowserWriteError(f"malformed manifest entry: {entry!r}")
    name, target = entry["name"], Path(entry["original"])
    if Path(name).name != name or target.name != name:
        raise BrowserWriteError(f"manifest entry {name!r} does not match its target {target}")
    resolved = target.resolve()
    if _RESTORABLE_DB.match(name) and resolved.parent == lib.database_dir().resolve():
        return target
    if name == "Library.cfg" and lib.preferences_root().resolve() in resolved.parents:
        return target
    raise BrowserWriteError(f"manifest entry {name!r} points outside Live's browser files: {target}")


def _read_manifest(folder: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise BrowserWriteError(f"no {MANIFEST_NAME} in {folder}") from error
    except ValueError as error:
        raise BrowserWriteError(f"{folder / MANIFEST_NAME} is not valid JSON: {error}") from error
    if not isinstance(manifest, dict) or manifest.get("format") != MANIFEST_FORMAT \
            or not isinstance(manifest.get("files"), list) or not manifest["files"]:
        raise BrowserWriteError(f"{folder / MANIFEST_NAME} is not a backup manifest of this tool")
    return manifest


def restore_backup(backup_dir: Path | str, dry_run: bool = False, *, live_check: LiveCheck | None = None,
                   root: Path | str | None = None, safety_backup: bool = True) -> dict[str, Any]:
    """Put the files of a backup made by this module back in place (Live must be closed).

    Every copy is verified against the manifest before anything is written. The
    database's ``-shm`` is deleted (SQLite rebuilds it) and its ``-wal`` is restored or
    deleted, so a stale journal never meets the restored database. Unless
    ``safety_backup`` is False, the current files are backed up first, so a restore can
    itself be undone.
    """
    root = Path(root) if root else backup_root()
    folder = Path(backup_dir)
    if not folder.is_dir():
        raise BrowserWriteError(f"backup folder not found: {folder}")
    if root.resolve() not in folder.resolve().parents:
        raise BrowserWriteError(f"only backups made by this tool under {root} can be restored")
    manifest = _read_manifest(folder)
    actions, targets, databases = [], [], []
    for entry in manifest["files"]:
        target = _restore_target(entry)
        targets.append(target)
        current = _sha256(target.read_bytes()) if target.is_file() else None
        if entry.get("absent"):
            actions.append({"file": str(target), "action": "delete" if current else "already absent"})
            continue
        copy = folder / entry["name"]
        if not copy.is_file() or _sha256(copy.read_bytes()) != entry.get("sha256"):
            raise BrowserWriteError(f"backup copy {copy} is missing or does not match its manifest hash")
        actions.append({"file": str(target),
                        "action": "unchanged" if current == entry["sha256"] else "restore"})
        if re.fullmatch(r"Live-files-\d+\.db", entry["name"], re.IGNORECASE):
            databases.append(target)
    result: dict[str, Any] = {"backup_dir": str(folder), "operation": manifest.get("operation"),
                              "created": manifest.get("created"), "files": actions}
    if dry_run:
        running = _running(live_check)
        result.update(dry_run=True, restored=False, live_running=running,
                      note="Nothing written. Run again with dry_run=false, with Live closed.")
        return result
    ensure_live_closed(live_check)
    if safety_backup:
        result["safety_backup"] = str(create_backup(
            [t for t in targets if t.exists()], f"before restoring {folder.name}", root=root))
    for db in databases:  # drop the journal first so it never meets the restored db
        for companion in (_shm(db), _wal(db)):
            if companion.exists():
                companion.unlink()
    for entry, target in zip(manifest["files"], targets):
        if entry.get("absent"):
            if target.exists():
                target.unlink()
            continue
        data = (folder / entry["name"]).read_bytes()
        atomic_write_bytes(target, data)
        if _sha256(target.read_bytes()) != entry["sha256"]:
            raise BrowserWriteError(f"{target} does not match the backup after restoring")
    result.update(dry_run=False, restored=True,
                  note="Restored and verified. Open Live to check the browser.")
    return result


# ---------------------------------------------------------------------------
# Library.cfg as bytes
# ---------------------------------------------------------------------------

_DECL = re.compile(rb"""^(?:\xef\xbb\xbf)?<\?xml[^>]*?encoding\s*=\s*["']([^"']+)["']""")
_INFOS_OPEN = re.compile(rb"<LabelInfos\s*>")
_INFOS_CLOSE = re.compile(rb"</LabelInfos\s*>")
_LABEL_OPEN = re.compile(rb"<LabelInfo(?=[\s/>])")
_ATTR = re.compile(rb"""\s+([A-Za-z_][\w.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_TAG_END = re.compile(rb"\s*/>")
_ENTITY = re.compile(r"&(#x[0-9a-fA-F]+|#[0-9]+|amp|lt|gt|quot|apos);")
_NAMED_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_ID_ATTR = re.compile(rb"""\sId\s*=\s*["'](\d+)["']""")


def _unescape(text: str) -> str:
    def replace(match):
        token = match.group(1)
        if token.startswith("#x"):
            return chr(int(token[2:], 16))
        if token.startswith("#"):
            return chr(int(token[1:]))
        return _NAMED_ENTITIES[token]
    return _ENTITY.sub(replace, text)


def _escape_attr(text: str, quote: bytes = b'"') -> bytes:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace('"', "&quot;") if quote == b'"' else text.replace("'", "&apos;")
    return text.encode("utf-8")


@dataclass
class _Attr:
    value: str
    start: int  # span of the raw value, inside the quotes
    end: int
    quote: bytes


@dataclass
class _Label:
    start: int
    end: int
    attrs: dict[str, _Attr]

    def get(self, name: str) -> str | None:
        attr = self.attrs.get(name)
        return attr.value if attr else None

    @property
    def uri(self) -> str:
        return self.get("Uri") or ""

    @property
    def is_collection(self) -> bool:
        return self.collection_index is not None

    @property
    def collection_index(self) -> int | None:
        match = re.fullmatch(r"color:colors=(\d+)", self.uri)
        return int(match.group(1)) if match and int(match.group(1)) in lib.COLLECTION_INDEXES else None

    @property
    def is_saved_search(self) -> bool:
        return self.uri.startswith("view:") and not self.uri.startswith("view:X-")

    def values(self) -> dict[str, str]:
        return {name: attr.value for name, attr in self.attrs.items()}


@dataclass
class LibraryCfg:
    path: Path | None
    data: bytes
    labels: list[_Label]
    close_start: int  # offset of </LabelInfos>

    @property
    def sha256(self) -> str:
        return _sha256(self.data)

    def collections(self) -> dict[int, _Label]:
        return {label.collection_index: label for label in self.labels if label.is_collection}

    def line_span(self, start: int, end: int) -> tuple[int, int]:
        line_start = self.data.rfind(b"\n", 0, start) + 1
        newline = self.data.find(b"\n", end)
        return line_start, (len(self.data) if newline < 0 else newline + 1)


def parse_library_cfg(data: bytes, path: Path | None = None) -> LibraryCfg:
    """Locate every ``<LabelInfo>`` and its attribute value spans; refuse unknown layouts.

    The byte-level reading is cross-checked against a real XML parser, so an edit made
    on these spans means exactly what it says.
    """
    where = path or "Library.cfg"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise LibraryDataError(f"{where}: UTF-16 is not supported, refusing to edit")
    declared = _DECL.match(data)
    if declared and declared.group(1).decode("ascii", "replace").strip().lower() not in ("utf-8", "utf8"):
        raise LibraryDataError(f"{where}: encoding {declared.group(1)!r} is not supported, refusing to edit")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise LibraryDataError(f"{where} is not valid XML: {error}") from error
    opens, closes = list(_INFOS_OPEN.finditer(data)), list(_INFOS_CLOSE.finditer(data))
    if len(opens) != 1 or len(closes) != 1 or closes[0].start() < opens[0].end():
        raise LibraryDataError(f"{where}: expected exactly one <LabelInfos> block; unknown layout")
    labels: list[_Label] = []
    cursor, stop = opens[0].end(), closes[0].start()
    while True:
        match = _LABEL_OPEN.search(data, cursor, stop)
        gap_end = match.start() if match else stop
        if data[cursor:gap_end].strip():
            raise LibraryDataError(f"{where}: unexpected content inside <LabelInfos>; unknown layout")
        if not match:
            break
        position, attrs = match.end(), {}
        while True:
            attr = _ATTR.match(data, position)
            if not attr:
                break
            name = attr.group(1).decode("ascii")
            group = 2 if attr.group(2) is not None else 3
            if name in attrs:
                raise LibraryDataError(f"{where}: duplicate attribute {name} in a LabelInfo")
            try:
                value = _unescape(attr.group(group).decode("utf-8"))
            except UnicodeDecodeError as error:
                raise LibraryDataError(f"{where}: attribute {name} is not UTF-8") from error
            attrs[name] = _Attr(value, attr.start(group), attr.end(group), b'"' if group == 2 else b"'")
            position = attr.end()
        end = _TAG_END.match(data, position)
        if not end:
            raise LibraryDataError(f"{where}: a LabelInfo is not a self-closing element; unknown layout")
        labels.append(_Label(match.start(), end.end(), attrs))
        cursor = end.end()
    infos = root.find(".//LabelInfos")
    if infos is None or any(child.tag != "LabelInfo" for child in infos) \
            or [dict(child.attrib) for child in infos] != [label.values() for label in labels]:
        raise LibraryDataError(f"{where}: LabelInfos could not be read unambiguously; refusing to edit")
    return LibraryCfg(path, data, labels, closes[0].start())


def read_library_cfg(path: Path | str) -> LibraryCfg:
    path = Path(path)
    if not path.is_file():
        raise LibraryDataError(f"Library.cfg not found: {path}")
    return parse_library_cfg(path.read_bytes(), path)


def _apply_edits(data: bytes, edits: list[tuple[int, int, bytes]]) -> bytes:
    out, position = [], 0
    for start, end, replacement in sorted(edits, key=lambda edit: (edit[0], edit[1])):
        if start < position:
            raise BrowserWriteError("overlapping Library.cfg edits")
        out += [data[position:start], replacement]
        position = end
    out.append(data[position:])
    return b"".join(out)


def _checked_cfg(new_data: bytes, expected: list[dict[str, str]], path: Path | None) -> bytes:
    """Re-parse the edited bytes and require exactly the expected LabelInfo attributes."""
    parsed = parse_library_cfg(new_data, path)
    if [label.values() for label in parsed.labels] != expected:
        raise BrowserWriteError("edited Library.cfg does not parse to the expected labels; nothing written")
    return new_data


def _check_display_name(name: Any, what: str = "name") -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{what} must be a non-empty string")
    name = name.strip()
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"{what} is longer than {MAX_NAME_LENGTH} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError(f"{what} must not contain control characters")
    return name


def _eol_and_indent(cfg: LibraryCfg, label: _Label) -> tuple[bytes, bytes]:
    line_start, line_end = cfg.line_span(label.start, label.end)
    line = cfg.data[line_start:line_end]
    eol = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"\r\n")
    indent = cfg.data[line_start:label.start]
    return eol, (indent if not indent.strip() else b"")


# ---------------------------------------------------------------------------
# Reading the current state
# ---------------------------------------------------------------------------

@dataclass
class _State:
    sources: lib.LibrarySources
    cfg: LibraryCfg
    rows: list[dict[str, Any]]
    names: dict[int, str]
    plugins_installed: int = 0
    by_id: dict[int, dict[str, Any]] = field(default_factory=dict)


def _read_raw_colors(files_db: Path) -> dict[int, int]:
    connection = lib.connect_readonly(files_db)
    try:
        return {file_id: int(colors or 0) for file_id, colors in connection.execute(
            "SELECT file_id, colors FROM files WHERE file_type = ? OR (colors & 254) != 0",
            (lib.PLUGIN_FILE_TYPE,))}
    except sqlite3.Error as error:
        raise LibraryDataError(f"Could not read {files_db.name}: {error}") from error
    finally:
        connection.close()


def _load_state(*, library_cfg=None, files_db=None, plugins_db=None, live_version=None,
                db_version=None) -> _State:
    sources = lib.resolve_sources(live_version=live_version, db_version=db_version,
                                  library_cfg=library_cfg, files_db=files_db, plugins_db=plugins_db)
    for key in ("library_cfg", "files_db", "plugins_db"):
        if getattr(sources, key) is None:
            raise LibraryDataError(sources.errors.get(key, f"{key} not found"))
    cfg = read_library_cfg(sources.library_cfg)
    rows = lib.read_browser_rows(sources.files_db)
    installed = lib.read_installed_plugins(sources.plugins_db)
    lib.classify_plugin_rows([row for row in rows if row["is_plugin"]], installed["plugins"])
    raw = _read_raw_colors(sources.files_db)
    for row in rows:
        if row["file_id"] not in raw:
            raise LibraryDataError("Live's browser database changed while it was being read; try again")
        row["colors"] = raw[row["file_id"]]
        row["collections"] = [i for i in lib.COLLECTION_INDEXES if row["colors"] >> i & 1]
    names = {}
    for index in lib.COLLECTION_INDEXES:
        label = cfg.collections().get(index)
        names[index] = (label.get("DisplayName") if label else None) or f"Collection {index}"
    state = _State(sources, cfg, rows, names,
                   plugins_installed=sum(1 for p in installed["plugins"] if p["enabled"]))
    state.by_id = {row["file_id"]: row for row in rows}
    return state


def _row_label(row: dict[str, Any]) -> str:
    if row.get("is_plugin"):
        text = f"{row['name']} ({row['format']}"
        if row.get("status") == "ghost":
            text += f", ghost: {row.get('reason')}"
        return text + ")"
    return f"{row['name']} ({row['item_type']})"


def _sorted_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (normalize(row["name"]), row.get("format", ""), row["file_id"]))


# ---------------------------------------------------------------------------
# Spec parsing and item resolution
# ---------------------------------------------------------------------------

_SPEC_KEYS = {"collections", "clear_ghosts"}
_OP_KEYS = {"set", "add", "remove", "rename", "visible"}
_FORMAT_SUFFIX = re.compile(r"^(.*\S)\s*\((vst2|vst3)\)$", re.IGNORECASE)
_ITEM_HELP = ("use a plugin name, a wildcard such as 'Archetype*', 'Name (VST2)', "
              "{'name': ..., 'format': 'VST2'|'VST3', 'kind': ...}, {'file_id': n} or {'top_by_use': n}")


def _parse_item(item: Any, where: str) -> dict[str, Any]:
    if isinstance(item, str):
        text = item.strip()
        if not text:
            raise ValueError(f"{where}: empty item")
        fmt = None
        suffix = _FORMAT_SUFFIX.match(text)
        if suffix:
            text, fmt = suffix.group(1), suffix.group(2).upper()
        kind = "pattern" if ("*" in text or "?" in text) else "name"
        return {"type": kind, "text": text, "format": fmt, "kind": None, "label": item.strip()}
    if isinstance(item, dict):
        keys = set(item)
        if keys == {"top_by_use"}:
            count = item["top_by_use"]
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_TOP_BY_USE:
                raise ValueError(f"{where}: top_by_use must be an integer between 1 and {MAX_TOP_BY_USE}")
            return {"type": "top", "count": count, "label": f"top_by_use {count}"}
        if keys == {"file_id"}:
            file_id = item["file_id"]
            if isinstance(file_id, bool) or not isinstance(file_id, int):
                raise ValueError(f"{where}: file_id must be an integer")
            return {"type": "file_id", "file_id": file_id, "label": f"file_id {file_id}"}
        if "name" in keys and keys <= {"name", "format", "kind"}:
            parsed = _parse_item(item["name"], where) if isinstance(item["name"], str) else None
            if not parsed or parsed["type"] not in ("name", "pattern"):
                raise ValueError(f"{where}: name must be a non-empty string")
            fmt = item.get("format")
            if fmt is not None:
                if not isinstance(fmt, str) or fmt.strip().upper() not in ("VST2", "VST3"):
                    raise ValueError(f"{where}: format must be 'VST2' or 'VST3'")
                parsed["format"] = fmt.strip().upper()
            kind = item.get("kind")
            if kind is not None:
                if not isinstance(kind, str) or normalize(kind) not in _KIND_ALIASES:
                    raise ValueError(f"{where}: kind must be instrument, effect or midi_effect")
                parsed["kind"] = _KIND_ALIASES[normalize(kind)]
            parsed["label"] = json.dumps(item, ensure_ascii=False)
            return parsed
    raise ValueError(f"{where}: unsupported item {item!r}; {_ITEM_HELP}")


def _parse_spec(spec: Any) -> dict[str, Any]:
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except ValueError as error:
            raise ValueError(f"spec is not valid JSON: {error}") from error
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object: {'collections': {...}, 'clear_ghosts': true}")
    unknown = set(spec) - _SPEC_KEYS
    if unknown:
        raise ValueError(f"unknown spec keys: {', '.join(sorted(map(str, unknown)))} "
                         f"(allowed: {', '.join(sorted(_SPEC_KEYS))})")
    collections = spec.get("collections") or {}
    if not isinstance(collections, dict):
        raise ValueError("spec.collections must be an object keyed by collection name or index 1-7")
    clear = spec.get("clear_ghosts", False)
    if not isinstance(clear, bool):
        raise ValueError("spec.clear_ghosts must be true or false")
    ops: dict[str, dict[str, Any]] = {}
    for key, op in collections.items():
        where = f"collection {key!r}"
        if isinstance(op, list):
            op = {"set": op}
        if not isinstance(op, dict):
            raise ValueError(f"{where}: expected an object with set/add/remove/rename/visible or a list")
        unknown = set(op) - _OP_KEYS
        if unknown:
            raise ValueError(f"{where}: unknown keys {', '.join(sorted(map(str, unknown)))} "
                             f"(allowed: {', '.join(sorted(_OP_KEYS))})")
        parsed: dict[str, Any] = {}
        for verb in ("set", "add", "remove"):
            if verb in op:
                if not isinstance(op[verb], list):
                    raise ValueError(f"{where}.{verb} must be a list")
                parsed[verb] = [_parse_item(item, f"{where}.{verb}") for item in op[verb]]
        if op.get("rename") is not None:
            parsed["rename"] = _check_display_name(op["rename"], f"{where}.rename")
        if "visible" in op:
            if not isinstance(op["visible"], bool):
                raise ValueError(f"{where}.visible must be true or false")
            parsed["visible"] = op["visible"]
        if not parsed:
            raise ValueError(f"{where}: nothing to do")
        ops[str(key).strip()] = parsed
    return {"collections": ops, "clear_ghosts": clear}


def _wildcard(pattern: str) -> re.Pattern[str]:
    text = normalize(pattern)
    return re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in text))


class _Resolver:
    """Maps spec items to browser rows. Only installed plugin rows are ever selected."""

    def __init__(self, rows: list[dict[str, Any]]):
        plugin_rows = [row for row in rows if row["is_plugin"]]
        self.by_id = {row["file_id"]: row for row in rows}
        self.installed = [row for row in plugin_rows if row["status"] == "installed"]
        self.ghosts = [row for row in plugin_rows if row["status"] == "ghost"]
        self.by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.installed:
            self.by_name[normalize(row["name"])].append(row)
        self.ghost_names = {normalize(row["name"]) for row in self.ghosts}
        # A plugin moved to another folder keeps its old use_count on a stale duplicate
        # row with the same device id; credit it to the installed row.
        stale: dict[str, int] = defaultdict(int)
        for row in self.ghosts:
            if row.get("reason") == "stale_duplicate":
                stale[row["device_id"]] += row["use_count"]
        self.scores = {row["file_id"]: row["use_count"] + stale.get(row["device_id"], 0)
                       for row in self.installed}
        self.top_requested = 0

    def ranking(self) -> list[dict[str, Any]]:
        """The ``top_by_use`` ranking actually used, for the plan report."""
        return [{"name": row["name"], "format": row["format"], "use_count": row["use_count"],
                 "use_count_of_moved_rows": self.scores[row["file_id"]] - row["use_count"],
                 "score": self.scores[row["file_id"]]} for row in self.top(self.top_requested)]

    def top(self, count: int) -> list[dict[str, Any]]:
        ranked = sorted((row for row in self.installed if self.scores[row["file_id"]] > 0),
                        key=lambda row: (-self.scores[row["file_id"]], normalize(row["name"]), row["format"]))
        return ranked[:count]

    def _not_found(self, item: dict[str, Any], removal: bool) -> str:
        text = item["text"]
        message = f"'{item['label']}' is not an installed plugin"
        if normalize(text) in self.ghost_names:
            return message + (" (only a ghost row has this name; ghosts are cleared with clear_ghosts)"
                              if removal else
                              " (only a ghost row has this name: Live no longer loads it, so it is never added)")
        if item.get("format") or item.get("kind"):
            same = self.by_name.get(normalize(text), [])
            if same:
                return message + " with that format/kind (installed as: " + ", ".join(
                    _row_label(row) for row in _sorted_rows(same)) + ")"
        names = {normalize(row["name"]): row["name"] for row in self.installed}
        close = difflib.get_close_matches(normalize(text), list(names), n=3, cutoff=0.6)
        return message + (f"; did you mean: {', '.join(names[c] for c in close)}?" if close else "")

    def resolve(self, item: dict[str, Any], *, removal: bool) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        """Rows for one item, plus warnings and errors.

        Additions need one row per name: if a name has a VST3 row and only VST2 rows
        besides it, the VST3 row is chosen (with a warning); any other duplicate is an
        error. Removals take every installed row of the name, so no format stays behind.
        """
        if item["type"] == "file_id":
            row = self.by_id.get(item["file_id"])
            if not row or not row["is_plugin"]:
                return [], [], [f"file_id {item['file_id']} is not a plugin row of Live's browser"]
            if row["status"] != "installed":
                return [], [], [f"file_id {item['file_id']} is a ghost row ({_row_label(row)}); "
                                "ghosts are only handled by clear_ghosts"]
            return [row], [], []
        if item["type"] == "top":
            self.top_requested = max(self.top_requested, item["count"])
            rows = self.top(item["count"])
            warnings = [] if len(rows) == item["count"] else [
                f"top_by_use {item['count']}: only {len(rows)} installed plugins have been used"]
            return rows, warnings, []
        if item["type"] == "name":
            groups = {normalize(item["text"]): self.by_name.get(normalize(item["text"]), [])}
        else:
            regex = _wildcard(item["text"])
            groups = {name: rows for name, rows in self.by_name.items() if regex.fullmatch(name)}

        def keep(row):
            return (not item.get("format") or row["format"] == item["format"]) and \
                   (not item.get("kind") or row["kind"] == item["kind"])

        groups = {name: [row for row in rows if keep(row)] for name, rows in groups.items()}
        groups = {name: rows for name, rows in groups.items() if rows}
        if not groups:
            if item["type"] == "name":
                return [], [], [self._not_found(item, removal)]
            return [], [f"'{item['label']}' matched no installed plugin"], []
        selected, warnings, errors = [], [], []
        for _name, rows in sorted(groups.items()):
            rows = _sorted_rows(rows)
            if removal or len(rows) == 1:
                selected += rows
                continue
            vst3 = [row for row in rows if row["format"] == "VST3"]
            others = [row for row in rows if row["format"] != "VST3"]
            if len(vst3) == 1 and all(row["format"] == "VST2" for row in others):
                selected.append(vst3[0])
                warnings.append(f"'{rows[0]['name']}' is installed as VST2 and VST3; using the VST3 "
                                f"(write '{rows[0]['name']} (VST2)' for the other)")
            else:
                errors.append(f"'{item['label']}' is ambiguous: " + "; ".join(
                    f"{_row_label(row)} [{row['kind']}, folder {row['folder']}, file_id {row['file_id']}]"
                    for row in rows) + ". Refusing; name one with {'file_id': n} or a format/kind")
        return selected, warnings, errors


def _resolve_collection(key: str, state: _State) -> tuple[int | None, str | None]:
    if key.isdigit():
        index = int(key)
        if index in lib.COLLECTION_INDEXES:
            return index, None
        return None, f"collection index {key} is out of range (1-7)"
    wanted = normalize(key)
    found = [index for index, name in state.names.items() if normalize(name) == wanted]
    if len(found) == 1:
        return found[0], None
    if not found:
        return None, (f"no collection named {key!r} (collections: "
                      + ", ".join(f"{i}={state.names[i]!r}" for i in lib.COLLECTION_INDEXES) + ")")
    return None, f"collection name {key!r} is used by indexes {found}; use the index"


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

def _counts(rows: Iterable[dict[str, Any]], bit: int, colors: dict[int, int]) -> dict[str, int]:
    members = [row for row in rows if colors[row["file_id"]] & bit]
    return {
        "items": len(members),
        "plugins": sum(1 for row in members if row["is_plugin"] and row.get("status") == "installed"),
        "ghosts": sum(1 for row in members if row["is_plugin"] and row.get("status") == "ghost"),
        "other": sum(1 for row in members if not row["is_plugin"]),
    }


def _labels(rows: Iterable[dict[str, Any]]) -> list[str]:
    return [_row_label(row) for row in _sorted_rows(rows)][:MAX_LISTED]


def _fingerprint(db_changes: list[dict[str, Any]], cfg_changes: list[dict[str, Any]]) -> str:
    payload = {"db": [[c["file_id"], c["colors_before"], c["colors_after"]] for c in db_changes],
               "cfg": [[c["index"], c["attribute"], c["before"], c["after"]] for c in cfg_changes]}
    return _sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def plan_organization(spec: Any, *, library_cfg: Path | str | None = None, files_db: Path | str | None = None,
                      plugins_db: Path | str | None = None, live_version: str | None = None,
                      db_version: int | str | None = None) -> dict[str, Any]:
    """Work out (without writing) what a declarative spec would change.

    ``spec``::

        {"collections": {"<name or index 1-7>": {"set": [...], "add": [...], "remove": [...],
                                                 "rename": "New name", "visible": true}},
         "clear_ghosts": true}

    Items are installed plugins only: exact names (case/accent-insensitive), simple
    wildcards (``*``, ``?``), ``"Name (VST2)"``, ``{"name", "format", "kind"}``,
    ``{"file_id": n}`` or ``{"top_by_use": n}``. A list instead of an object means
    ``set``. ``set`` governs installed plugins only: other items (samples, presets) and
    ghost rows in the collection are left as they are. ``clear_ghosts`` clears the
    collection bits of ghost rows (rows are never deleted).
    """
    parsed = _parse_spec(spec)
    state = _load_state(library_cfg=library_cfg, files_db=files_db, plugins_db=plugins_db,
                        live_version=live_version, db_version=db_version)
    resolver = _Resolver(state.rows)
    errors: list[str] = []
    warnings: list[str] = []
    before = {row["file_id"]: row["colors"] for row in state.rows}
    after = dict(before)
    touched: set[int] = set()
    added: dict[int, list] = defaultdict(list)
    removed: dict[int, list] = defaultdict(list)
    cleared: dict[int, list] = defaultdict(list)
    cfg_changes: list[dict[str, Any]] = []
    final_names = dict(state.names)
    cfg_collections = state.cfg.collections()
    targets: dict[int, str] = {}

    for key, op in parsed["collections"].items():
        index, error = _resolve_collection(key, state)
        if error:
            errors.append(error)
            continue
        if index in targets:
            errors.append(f"collection {index} appears twice in the spec ({targets[index]!r} and {key!r})")
            continue
        targets[index] = key
        bit = 1 << index
        where = f"collection {index} {state.names[index]!r}"

        def collect(verb, removal):
            ids = set()
            for item in op.get(verb, []):
                rows, item_warnings, item_errors = resolver.resolve(item, removal=removal)
                warnings.extend(f"{where} {verb}: {text}" for text in item_warnings)
                errors.extend(f"{where} {verb}: {text}" for text in item_errors)
                ids |= {row["file_id"] for row in rows}
            return ids

        set_ids = collect("set", False) if "set" in op else None
        add_ids = collect("add", False)
        remove_ids = collect("remove", True)
        conflict = ((set_ids or set()) | add_ids) & remove_ids
        if conflict:
            errors.append(f"{where}: both added and removed: "
                          + ", ".join(_labels(state.by_id[i] for i in conflict)))
        members = {row["file_id"] for row in resolver.installed if row["colors"] & bit}
        target = set(members) if set_ids is None else set(set_ids)
        target = (target | add_ids) - remove_ids
        for file_id in target - members:
            after[file_id] |= bit
            touched.add(file_id)
            added[index].append(state.by_id[file_id])
        for file_id in members - target:
            after[file_id] &= ~bit
            touched.add(file_id)
            removed[index].append(state.by_id[file_id])

        label = cfg_collections.get(index)
        for attribute, wanted in (("DisplayName", op.get("rename")),
                                  ("IsEnabled", None if "visible" not in op else
                                   ("true" if op["visible"] else "false"))):
            if wanted is None:
                continue
            if label is None or attribute not in label.attrs:
                errors.append(f"{where}: Library.cfg has no {attribute} for this collection; cannot change it")
                continue
            current = label.get(attribute)
            if attribute == "IsEnabled" and current.strip().lower() == wanted:
                continue
            if attribute == "DisplayName":
                final_names[index] = wanted
                if current == wanted:
                    continue
            cfg_changes.append({"index": index, "attribute": attribute, "before": current, "after": wanted})

    if parsed["clear_ghosts"]:
        for row in resolver.ghosts:
            if row["colors"] & COLLECTION_MASK:
                for index in row["collections"]:
                    cleared[index].append(row)
                after[row["file_id"]] &= ~COLLECTION_MASK
                touched.add(row["file_id"])

    renamed = {change["index"] for change in cfg_changes if change["attribute"] == "DisplayName"}
    same_name: dict[str, list[int]] = defaultdict(list)
    for index in lib.COLLECTION_INDEXES:
        same_name[normalize(final_names[index])].append(index)
    for indexes in same_name.values():
        if len(indexes) > 1 and set(indexes) & renamed:
            errors.append(f"collections {indexes} would share the name {final_names[indexes[0]]!r}")

    for file_id in touched:
        after[file_id] |= 1  # bit 0 is always set on a browser row
    db_changes = []
    for file_id in sorted(touched):
        if after[file_id] == before[file_id]:
            continue
        row = state.by_id[file_id]
        db_changes.append({
            "file_id": file_id, "name": row["name"], "format": row.get("format"),
            "status": row.get("status"), "device_id": row["device_id"],
            "colors_before": before[file_id], "colors_after": after[file_id],
            "collections_before": [state.names[i] for i in lib.COLLECTION_INDEXES if before[file_id] >> i & 1],
            "collections_after": [final_names[i] for i in lib.COLLECTION_INDEXES if after[file_id] >> i & 1],
        })

    changed_indexes = sorted(set(targets) | set(cleared))
    collections = []
    for index in changed_indexes:
        bit = 1 << index
        stays = [row for row in state.rows if before[row["file_id"]] & bit and after[row["file_id"]] & bit]
        entry: dict[str, Any] = {
            "index": index, "color": lib.COLLECTION_COLORS[index], "name": state.names[index],
            "add": _labels(added[index]), "remove": _labels(removed[index]),
            "keep": _labels(r for r in stays if r["is_plugin"] and r["status"] == "installed"),
            "ghosts_cleared": _labels(cleared[index]),
            "ghosts_kept": _labels(r for r in stays if r["is_plugin"] and r["status"] == "ghost"),
            "other_items_kept": _labels(r for r in stays if not r["is_plugin"]),
            "counts": {"before": _counts(state.rows, bit, before), "after": _counts(state.rows, bit, after)},
        }
        for change in cfg_changes:
            if change["index"] == index:
                key = "rename" if change["attribute"] == "DisplayName" else "visible"
                entry[key] = {"before": change["before"], "after": change["after"]}
        collections.append(entry)

    ghosts_cleared = _sorted_rows({row["file_id"]: row for rows in cleared.values() for row in rows}.values())
    totals = [{"index": i, "name": final_names[i],
               "before": _counts(state.rows, 1 << i, before)["items"],
               "after": _counts(state.rows, 1 << i, after)["items"]} for i in lib.COLLECTION_INDEXES]
    plan: dict[str, Any] = {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "sources": {"library_cfg": str(state.sources.library_cfg), "files_db": str(state.sources.files_db),
                    "plugins_db": str(state.sources.plugins_db)},
        "spec": spec if not isinstance(spec, str) else json.loads(spec),
        "collections": collections,
        "ghosts_cleared": [
            dict({"name": row["name"], "format": row["format"], "reason": row["reason"],
                  "collections": [state.names[i] for i in row["collections"]]},
                 **({"installed_as": row["installed_as"]} if row.get("installed_as") else {}))
            for row in ghosts_cleared],
        "totals": totals,
        "top_by_use": resolver.ranking(),
        "db_changes": db_changes,
        "cfg_changes": cfg_changes,
        "fingerprint": _fingerprint(db_changes, cfg_changes),
    }
    plan["simulation"] = _simulation_text(plan)
    return plan


def _simulation_text(plan: dict[str, Any]) -> str:
    lines = []
    for error in plan["errors"]:
        lines.append(f"ERROR: {error}")
    for warning in plan["warnings"]:
        lines.append(f"warning: {warning}")
    for entry in plan["collections"]:
        counts = entry["counts"]
        lines.append(f"Collection {entry['index']} \"{entry['name']}\" ({entry['color']}): "
                     f"{counts['before']['items']} -> {counts['after']['items']} items")
        if "rename" in entry:
            lines.append(f"  rename: \"{entry['rename']['before']}\" -> \"{entry['rename']['after']}\"")
        if "visible" in entry:
            lines.append(f"  visible: {entry['visible']['before']} -> {entry['visible']['after']}")
        for key, title in (("add", "+ add"), ("remove", "- remove"), ("keep", "= keep"),
                           ("ghosts_cleared", "x ghosts cleared"), ("ghosts_kept", "  ghosts kept"),
                           ("other_items_kept", "  other items kept")):
            if entry[key]:
                lines.append(f"  {title} ({len(entry[key])}): " + ", ".join(entry[key]))
    if plan["top_by_use"]:
        lines.append("top_by_use ranking: " + ", ".join(
            f"{item['name']} ({item['format']}) {item['score']}"
            + (f" [{item['use_count_of_moved_rows']} from a moved row]" if item["use_count_of_moved_rows"] else "")
            for item in plan["top_by_use"]))
    if plan["ghosts_cleared"]:
        lines.append(f"Ghost rows cleared from collections: {len(plan['ghosts_cleared'])} (rows kept in the db)")
    lines.append(f"Writes: {len(plan['db_changes'])} row(s) in the Live-files db, "
                 f"{len(plan['cfg_changes'])} edit(s) in Library.cfg."
                 + ("" if plan["db_changes"] or plan["cfg_changes"] else " Nothing to change."))
    lines.append("Applies only with Live closed; dry_run is the default.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

def _write_colors(files_db: Path, changes: list[dict[str, Any]]) -> None:
    connection = sqlite3.connect(str(files_db), timeout=5, isolation_level=None)
    try:
        have = {row[1] for row in connection.execute("PRAGMA table_info(files)")}
        if not {"file_id", "colors", "file_type", "device_id"} <= have:
            raise BrowserWriteError(f"{files_db.name}: unexpected files table layout; nothing written")
        triggers = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'files'").fetchone()[0]
        if triggers:
            raise BrowserWriteError(f"{files_db.name}: the files table has triggers now; refusing to write")
        # Table-scoped check: a whole-db check would hit the FTS table, whose tokenizer
        # only exists inside Live.
        if connection.execute("PRAGMA quick_check(files)").fetchone()[0] != "ok":
            raise BrowserWriteError(f"{files_db.name} failed its integrity check; nothing written")
        connection.execute("BEGIN IMMEDIATE")
        try:
            for change in changes:
                cursor = connection.execute(
                    "UPDATE files SET colors = ? WHERE file_id = ? AND colors = ? AND file_type = ? "
                    "AND COALESCE(device_id, '') = ?",
                    (change["colors_after"], change["file_id"], change["colors_before"],
                     lib.PLUGIN_FILE_TYPE, change["device_id"] or ""))
                if cursor.rowcount != 1:
                    raise BrowserWriteError(
                        f"row {change['file_id']} ({change['name']}) changed since planning; nothing written")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        for change in changes:
            value = connection.execute("SELECT colors FROM files WHERE file_id = ?",
                                       (change["file_id"],)).fetchone()
            if not value or value[0] != change["colors_after"]:
                raise BrowserWriteError(f"row {change['file_id']} did not keep the new colours")
        if connection.execute("PRAGMA quick_check(files)").fetchone()[0] != "ok":
            raise BrowserWriteError(f"{files_db.name} failed its integrity check after writing")
    finally:
        connection.close()


def _write_cfg_changes(path: Path, changes: list[dict[str, Any]]) -> None:
    cfg = read_library_cfg(path)
    collections = cfg.collections()
    edits, expected = [], [label.values() for label in cfg.labels]
    for change in changes:
        label = collections.get(change["index"])
        attr = label.attrs.get(change["attribute"]) if label else None
        if attr is None or attr.value != change["before"]:
            raise BrowserWriteError(f"Library.cfg changed since planning (collection {change['index']}); "
                                    "nothing written")
        edits.append((attr.start, attr.end, _escape_attr(change["after"], attr.quote)))
        expected[cfg.labels.index(label)][change["attribute"]] = change["after"]
    atomic_write_bytes(path, _checked_cfg(_apply_edits(cfg.data, edits), expected, path))


def _rollback(folder: Path) -> str:
    try:
        restore_backup(folder, live_check=lambda: [], root=folder.parent, safety_backup=False)
        return f"the backup was restored automatically ({folder})"
    except Exception as error:  # noqa: BLE001 - report, the original error is raised
        return f"AUTOMATIC RESTORE FAILED ({error}); restore {folder} by hand with Live closed"


def apply_organization(plan: dict[str, Any], dry_run: bool = True, *, live_check: LiveCheck | None = None,
                       backup_dir_root: Path | str | None = None) -> dict[str, Any]:
    """Apply a plan from :func:`plan_organization` (dry run by default).

    The spec is planned again from the current files and must produce exactly the same
    changes (same rows, colours and names); otherwise nothing is written and the new plan
    has to be reviewed. Live must be closed.
    """
    if not isinstance(plan, dict) or "spec" not in plan or "fingerprint" not in plan:
        raise ValueError("pass the object returned by plan_organization")
    if plan.get("errors"):
        raise BrowserWriteError("the plan has errors, nothing applied: " + "; ".join(plan["errors"]))
    if dry_run:
        return {"dry_run": True, "applied": False, "live_running": _running(live_check),
                "note": "Nothing written. Close Live and run again with dry_run=false to apply.",
                "plan": plan}
    ensure_live_closed(live_check)
    sources = plan["sources"]
    fresh = plan_organization(plan["spec"], library_cfg=sources["library_cfg"], files_db=sources["files_db"],
                              plugins_db=sources["plugins_db"])
    if fresh["errors"]:
        raise BrowserWriteError("planning again failed, nothing applied: " + "; ".join(fresh["errors"]))
    if fresh["fingerprint"] != plan["fingerprint"]:
        raise BrowserWriteError(
            "Live's files changed since this plan was made (now: " + str(len(fresh["db_changes"]))
            + " db rows / " + str(len(fresh["cfg_changes"])) + " Library.cfg edits). Nothing applied; "
            "make the plan again and review it.")
    if not fresh["db_changes"] and not fresh["cfg_changes"]:
        return {"dry_run": False, "applied": False, "note": "Nothing to change.", "plan": fresh}
    cfg_path, db_path = Path(sources["library_cfg"]), Path(sources["files_db"])
    targets = ([cfg_path] if fresh["cfg_changes"] else []) + ([db_path, _wal(db_path)] if fresh["db_changes"] else [])
    folder = create_backup(targets, "organize_plugins", root=backup_dir_root)
    try:
        if fresh["db_changes"]:
            _write_colors(db_path, fresh["db_changes"])
        if fresh["cfg_changes"]:
            _write_cfg_changes(cfg_path, fresh["cfg_changes"])
    except Exception as error:
        raise BrowserWriteError(f"writing failed ({error}); {_rollback(folder)}") from error
    problems = _verify_applied(fresh, cfg_path, db_path)
    verified = not problems
    return {
        "dry_run": False, "applied": True, "verified": verified,
        "backup_dir": str(folder),
        "rows_updated": len(fresh["db_changes"]), "library_cfg_edits": len(fresh["cfg_changes"]),
        "simulation": fresh["simulation"],
        "undo": f"restore_browser_backup with path {folder} (Live closed)",
        "note": "Open Live and check the browser." + ("" if verified else
                                                      " WARNING: " + "; ".join(problems)),
    }


def _verify_applied(plan: dict[str, Any], cfg_path: Path, db_path: Path) -> list[str]:
    """Read both files back (read-only) and list anything that differs from the plan."""
    problems = []
    if plan["db_changes"]:
        now = _read_raw_colors(db_path)
        problems += [f"row {c['file_id']} ({c['name']}) has colors {now.get(c['file_id'])}, "
                     f"expected {c['colors_after']}" for c in plan["db_changes"]
                     if now.get(c["file_id"]) != c["colors_after"]]
    if plan["cfg_changes"]:
        collections = read_library_cfg(cfg_path).collections()
        problems += [f"collection {c['index']} {c['attribute']} is {collections[c['index']].get(c['attribute'])!r}"
                     for c in plan["cfg_changes"]
                     if collections.get(c["index"]) is None
                     or collections[c["index"]].get(c["attribute"]) != c["after"]]
    return problems


# ---------------------------------------------------------------------------
# Saved-search labels (3C.4)
# ---------------------------------------------------------------------------

def label_settings(creator: str, kinds: Iterable[str] = LABEL_KINDS, archs: Iterable[str] = LABEL_ARCHS) -> dict:
    """``Settings`` JSON of a saved search, in the same shape as Live's "Arturia" label."""
    return {"group": [{"data": "device"}],
            "filter": [{"kind": ["|".join(kinds)], "arch": ["|".join(archs)],
                        "keywords": [f"Creator|{creator}"]}],
            "sort": {"weight": "standard"}}


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _choices(value: Any, allowed: tuple[str, ...], what: str) -> tuple[str, ...]:
    if value is None:
        return allowed
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not items:
        raise ValueError(f"filter.{what} must be a non-empty list of: {', '.join(allowed)}")
    wanted = {str(item).strip().lower() for item in items}
    unknown = wanted - set(allowed)
    if unknown:
        raise ValueError(f"filter.{what}: unknown {', '.join(sorted(unknown))} (allowed: {', '.join(allowed)})")
    return tuple(choice for choice in allowed if choice in wanted)


def _parse_label_filter(filter: Any) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    if isinstance(filter, str):
        filter = {"creator": filter}
    if not isinstance(filter, dict):
        raise ValueError("filter must be {'creator': 'Vendor', 'kind': [...], 'arch': [...]} or a vendor name")
    unknown = set(filter) - {"creator", "kind", "arch"}
    if unknown:
        raise ValueError(f"filter: unknown keys {', '.join(sorted(map(str, unknown)))}")
    creator = _check_display_name(filter.get("creator"), "filter.creator")
    if "|" in creator:
        raise ValueError("filter.creator must not contain '|'")
    return creator, _choices(filter.get("kind"), LABEL_KINDS, "kind"), _choices(filter.get("arch"), LABEL_ARCHS, "arch")


def _creator_report(creator: str, plugins_db: Path | str | None) -> tuple[dict[str, Any], list[str]]:
    try:
        path = Path(plugins_db) if plugins_db else lib.find_plugins_db()
        plugins = [p for p in lib.read_installed_plugins(path)["plugins"] if p["enabled"]]
    except LibraryDataError as error:
        return {"checked": False}, [f"installed plugins not checked: {error}"]
    exact = sorted({p["name"] for p in plugins if p["vendor"] == creator}, key=normalize)
    loose = sorted({p["vendor"] for p in plugins
                    if normalize(p["vendor"]) == normalize(creator) and p["vendor"] != creator})
    warnings = []
    if not exact:
        warnings.append(f"no installed plugin has vendor {creator!r} right now; the label will only "
                        "show items Live tags with that creator")
    if loose:
        warnings.append(f"installed plugins spell the vendor as {', '.join(map(repr, loose))}; "
                        "Live may match the creator exactly")
    return {"checked": True, "installed_plugins": len(exact), "examples": exact[:20]}, warnings


def _library_cfg_path(library_cfg: Path | str | None, live_version: str | None) -> Path:
    return Path(library_cfg) if library_cfg else lib.find_library_cfg(live_version)


def _label_names(cfg: LibraryCfg) -> dict[str, str]:
    return {normalize(label.get("DisplayName")): label.uri for label in cfg.labels
            if label.get("DisplayName") and (label.is_collection or label.is_saved_search)}


def _insert_label(cfg: LibraryCfg, name: str, settings: dict, label_id: int,
                  label_uuid: str) -> tuple[bytes, dict[str, Any]]:
    if not cfg.labels:
        raise LibraryDataError("Library.cfg has no LabelInfo to copy the layout from; refusing")
    saved = [label for label in cfg.labels if label.is_saved_search]
    builtin = [label for label in cfg.labels if label.uri.startswith("view:X-")]
    if saved:
        anchor = saved[-1]
        position = cfg.line_span(anchor.start, anchor.end)[1]
        after = anchor.get("DisplayName") or anchor.uri
    elif builtin:
        anchor = builtin[0]
        position = cfg.line_span(anchor.start, anchor.end)[0]
        after = "before the built-in views"
    else:
        anchor = cfg.labels[-1]
        position = cfg.line_span(anchor.start, anchor.end)[1]
        after = anchor.get("DisplayName") or anchor.uri
    eol, indent = _eol_and_indent(cfg, anchor)
    values = {"Id": str(label_id), "Uri": f"view:{label_uuid}", "DisplayName": name, "IconName": "",
              "Settings": _compact_json(settings), "IsEnabled": "true",
              "GroupRule": _compact_json(LABEL_GROUP_RULE)}
    line = (indent + b'<LabelInfo Id="' + values["Id"].encode() + b'" Uri="' + values["Uri"].encode()
            + b'" DisplayName="' + _escape_attr(name) + b'" IconName="" Settings=\''
            + _escape_attr(values["Settings"], b"'") + b'\' IsEnabled="true" GroupRule=\''
            + _escape_attr(values["GroupRule"], b"'") + b"' />" + eol)
    expected = [label.values() for label in cfg.labels]
    insert_at = sum(1 for label in cfg.labels if label.start < position)
    expected.insert(insert_at, values)
    new_data = _checked_cfg(cfg.data[:position] + line + cfg.data[position:], expected, cfg.path)
    return new_data, {"line": line.decode("utf-8").strip(), "inserted_after": after, "position": insert_at}


def _write_label_change(path: Path, operation: str, build: Callable[[LibraryCfg], tuple[bytes, dict]],
                        dry_run: bool, live_check: LiveCheck | None,
                        backup_dir_root: Path | str | None) -> dict[str, Any]:
    cfg = read_library_cfg(path)
    new_data, info = build(cfg)
    result: dict[str, Any] = {"library_cfg": str(path), **info}
    if dry_run:
        result.update(dry_run=True, applied=False, live_running=_running(live_check),
                      note="Nothing written. Applies only with Live closed; run again with dry_run=false.")
        return result
    ensure_live_closed(live_check)
    cfg = read_library_cfg(path)  # Live may have rewritten it while closing
    new_data, info = build(cfg)
    folder = create_backup([path], operation, root=backup_dir_root)
    try:
        atomic_write_bytes(path, new_data)
    except Exception as error:
        raise BrowserWriteError(f"writing failed ({error}); {_rollback(folder)}") from error
    result.update(info, dry_run=False, applied=True, backup_dir=str(folder),
                  undo=f"restore_browser_backup with path {folder} (Live closed)",
                  note="Open Live: the label shows in the browser sidebar.")
    return result


def create_label(name: str, filter: Any, dry_run: bool = True, *, library_cfg: Path | str | None = None,
                 plugins_db: Path | str | None = None, live_version: str | None = None,
                 live_check: LiveCheck | None = None, backup_dir_root: Path | str | None = None) -> dict[str, Any]:
    """Add a saved search (``view:<new uuid>``) that lists one creator's items.

    ``filter`` is a vendor name or ``{"creator": ..., "kind": [...], "arch": [...]}`` with
    kinds from device/preset/plugin and archs from vst2/vst3/au2/au3 (default: all, as in
    the "Arturia" label). The new line is inserted after the last saved search, with the
    same indentation and line ending; nothing else in the file changes.
    """
    name = _check_display_name(name)
    creator, kinds, archs = _parse_label_filter(filter)
    settings = label_settings(creator, kinds, archs)
    path = _library_cfg_path(library_cfg, live_version)
    matches, warnings = _creator_report(creator, plugins_db)

    def build(cfg: LibraryCfg):
        taken = _label_names(cfg)
        if normalize(name) in taken:
            raise BrowserWriteError(f"a label or collection named {name!r} already exists ({taken[normalize(name)]})")
        ids = [int(value) for value in _ID_ATTR.findall(cfg.data)]
        label_uuid = str(uuid.uuid4())
        new_data, info = _insert_label(cfg, name, settings, max(ids, default=0) + 1, label_uuid)
        info.update(name=name, uri=f"view:{label_uuid}", settings=settings, group_rule=LABEL_GROUP_RULE)
        return new_data, info

    result = _write_label_change(path, "create_browser_label", build, dry_run, live_check, backup_dir_root)
    result.update(creator_matches=matches, warnings=warnings)
    return result


def remove_label(name: str, dry_run: bool = True, *, library_cfg: Path | str | None = None,
                 live_version: str | None = None, live_check: LiveCheck | None = None,
                 backup_dir_root: Path | str | None = None) -> dict[str, Any]:
    """Remove one saved search by name (never a collection or a built-in entry)."""
    name = _check_display_name(name)
    path = _library_cfg_path(library_cfg, live_version)

    def build(cfg: LibraryCfg):
        found = [label for label in cfg.labels
                 if label.is_saved_search and normalize(label.get("DisplayName")) == normalize(name)]
        if not found:
            other = [label for label in cfg.labels if normalize(label.get("DisplayName")) == normalize(name)]
            if other:
                raise BrowserWriteError(f"{name!r} is not a saved search ({other[0].uri}); only labels can be removed")
            available = [label.get("DisplayName") or label.uri for label in cfg.labels if label.is_saved_search]
            raise BrowserWriteError(f"no saved search named {name!r} (saved searches: "
                                    + (", ".join(map(repr, available)) or "none") + ")")
        if len(found) > 1:
            raise BrowserWriteError(f"{len(found)} saved searches are named {name!r}; refusing to guess")
        label = found[0]
        line_start, line_end = cfg.line_span(label.start, label.end)
        if cfg.data[line_start:line_end].strip() == cfg.data[label.start:label.end]:
            start, end = line_start, line_end
        else:
            start, end = label.start, label.end
        expected = [item.values() for item in cfg.labels if item is not label]
        new_data = _checked_cfg(cfg.data[:start] + cfg.data[end:], expected, cfg.path)
        return new_data, {"name": label.get("DisplayName"), "uri": label.uri,
                          "line": cfg.data[label.start:label.end].decode("utf-8")}

    return _write_label_change(path, "remove_browser_label", build, dry_run, live_check, backup_dir_root)
