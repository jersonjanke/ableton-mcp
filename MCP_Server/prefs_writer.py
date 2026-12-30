"""Write a short, allowed list of Live preferences to ``Preferences.cfg`` (3B.4c).

``live_prefs`` is the read side. The file is self-describing and has no checksum, length
or offset fields, so the safe way to edit it is to decode everything, change the leaves
asked for and encode everything again.

Safety model
------------
* Live reads the file at startup and rewrites it, so a write is refused while Live or its
  indexer is running (the check fails closed).
* Only the leaves in ``ALLOWED`` can change. Account, licence, audio driver/device, paths and
  enums whose numbers were never checked in Live are out.
* The types enclosing each field must match a known Live version (``schema_compatibility``).
* The file must decode completely and encode back byte for byte before anything changes.
* The new bytes are decoded again: undoing the requested changes in memory must give the
  original tree, ids and credentials included.
* Backup with SHA-256 manifest first, then an atomic write that is read back. A failed
  write restores the original bytes.
"""
from __future__ import annotations

import datetime
import math
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Union

from . import browser_writer as bw
from . import live_prefs as lp

BACKUP_PREFIX = "preferencias"
PREFS_NAME = "Preferences.cfg"
MAX_CHANGES = 64


class PrefsWriteError(Exception):
    """A change was refused or failed; the preferences file is as it was."""


# -- encoder ------------------------------------------------------------------

def _typeref(name: str) -> bytes:
    raw = name.encode("ascii")
    return b"\x00" + bytes([len(raw)]) + raw


def _wstr(text: str) -> bytes:
    raw = text.encode("utf-16-le", "surrogatepass")
    return struct.pack("<I", len(raw) // 2) + raw


_PACK = {lp.INT32: "<i", lp.FLOAT32: "<f", lp.FLOAT64: "<d", lp.INT64: "<q"}


def _primitive(code: int, value: Any) -> bytes:
    if code == lp.BOOL:
        return b"\x01" if value else b"\x00"
    if code in _PACK:
        return struct.pack(_PACK[code], value)
    if code == lp.STRING:
        return _wstr(value)
    if code == lp.POINT:
        return struct.pack("<2i", *value)
    if code == lp.RECT:
        return struct.pack("<4i", *value)
    if code in (lp.BLOB, lp.BYTES):
        return struct.pack("<I", len(value)) + bytes(value)
    raise PrefsWriteError("cannot encode primitive type 0x%02x" % code)


def _encode_node(schema: lp.Schema, node: Union[lp.RawCompound, lp.RawContainer], out: bytearray) -> None:
    if isinstance(node, lp.RawContainer):
        out += struct.pack("<I", node.next_id)
        for item in node.items:
            out += _typeref(item.type) + struct.pack("<I", item.id)
            _encode_node(schema, item.value, out)
        out += b"\x00\x00"
        return
    for fname, ftype in schema.types[node.type].fields:
        value = node.fields[fname]
        if isinstance(ftype, int):
            out += _primitive(ftype, value)
        else:
            _encode_node(schema, value, out)


def encode(raw: lp.RawPrefs) -> bytes:
    """The bytes of a completely decoded file (inverse of ``live_prefs.parse_raw``)."""
    if raw.schema is None or raw.root is None or not raw.complete:
        raise PrefsWriteError("the preferences file was not decoded completely")
    schema = raw.schema
    out = bytearray(lp.MAGIC + struct.pack("<BI", schema.format_version, schema.revision))
    out += _typeref(schema.root) + struct.pack("<I", len(schema.types))
    for tdef in schema.types.values():
        out += _typeref(tdef.name)
        if tdef.fields is None:
            out += struct.pack("<i", -1)
            continue
        out += struct.pack("<i", len(tdef.fields))
        for fname, ftype in tdef.fields:
            out += _wstr(fname) + (bytes([ftype]) if isinstance(ftype, int) else _typeref(ftype))
    _encode_node(schema, raw.root, out)
    return bytes(out)


# -- addressing ---------------------------------------------------------------

@dataclass
class Leaf:
    """One scalar value and where it lives in the raw tree."""
    path: str
    holder: lp.RawCompound
    field: str
    code: int
    types: tuple[str, ...]  # compound types from the root down to the holder

    @property
    def value(self) -> Any:
        return self.holder.fields[self.field]


def iter_raw_leaves(raw: lp.RawPrefs) -> Iterator[Leaf]:
    """Every scalar with the same dotted path get_live_preferences shows; sensitive subtrees are skipped."""
    schema = raw.schema

    def compound(node: lp.RawCompound, path: str, types: tuple[str, ...]) -> Iterator[Leaf]:
        if lp.is_sensitive_name(node.type):
            return
        types += (node.type,)
        fields = schema.types[node.type].fields
        collapse = len(fields) == 1 and fields[0][0] == "Value"
        for fname, ftype in fields:
            if not collapse and lp.is_sensitive_name(fname):
                continue
            here = path if collapse else ("%s.%s" % (path, fname) if path else fname)
            value = node.fields[fname]
            if isinstance(value, lp.RawCompound):
                yield from compound(value, here, types)
            elif isinstance(value, lp.RawContainer):
                yield from container(value, here, types)
            else:
                yield Leaf(here, node, fname, ftype, types)

    def container(node: lp.RawContainer, path: str, types: tuple[str, ...]) -> Iterator[Leaf]:
        if lp.is_sensitive_name(node.type):
            return
        seen: dict[str, int] = {}
        for index, item in enumerate(node.items):
            if node.type == "List<Compound>":
                seen[item.type] = seen.get(item.type, 0) + 1
                key = item.type if seen[item.type] == 1 else "%s#%d" % (item.type, seen[item.type])
                here = "%s.%s" % (path, key)
            elif node.type.startswith("Slot<") and len(node.items) == 1:
                here = path
            else:
                here = "%s[%d]" % (path, index)
            yield from compound(item.value, here, types)

    yield from compound(raw.root, "", ())


# -- allowed fields -------------------------------------------------------------

def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be true or false")
    return value


def _count_in(value: Any) -> int:
    if isinstance(value, bool) or value not in (0, 1, 2, 3):
        raise ValueError("must be 0 (none), 1 (1 bar), 2 (2 bars) or 3 (4 bars)")
    return int(value)


def _gui_scale(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not 50 <= value <= 200:
        raise ValueError("must be a number from 50 to 200 (percent)")
    return struct.unpack("<f", struct.pack("<f", float(value)))[0]


_SONG = "PreferenceMembers.SongPrefData."
_SONG_BOOLS = (
    "ExclusiveArm", "ExclusiveSolo", "MetronomeEnableOnlyWhileRecording", "StartTransportWithRecord",
    "StartTransportWithTapTempo", "RecordOnSceneLaunch", "SelectOnLaunch", "LongClipAutoAutoWarp",
    "CreateAnalysisFile", "ClipDefaultHiQ", "ChaseNotes", "HighlightScale", "ShowWaveformZoomUnitsAsDb")
ALLOWED: list[tuple[re.Pattern, Callable[[Any], Any], str]] = [
    (re.compile(re.escape(_SONG) + "(?:%s)" % "|".join(_SONG_BOOLS)), _boolean,
     "%s{%s}: true/false" % (_SONG, ", ".join(_SONG_BOOLS))),
    (re.compile(re.escape(_SONG + "CountInInBars")), _count_in,
     _SONG + "CountInInBars: 0 none, 1 = 1 bar, 2 = 2 bars, 3 = 4 bars"),
    (re.compile(r"PreferenceMembers\.RecordManagerPrefs\.RestartOnDropouts"), _boolean,
     "PreferenceMembers.RecordManagerPrefs.RestartOnDropouts: true/false"),
    (re.compile(r"PreferenceMembers\.PluginManager\.(?:MultipleWindows|AutoHidePluginWindow|AutoOpenCustomEditor)"),
     _boolean, "PreferenceMembers.PluginManager.{MultipleWindows, AutoHidePluginWindow, AutoOpenCustomEditor}: true/false"),
    (re.compile(r"SongAgent\.MidiIO\.Preferences\.(?:InDevicePrefs\[\d+\]\.(?:TrackOnOff|SyncOnOff|RemoteOnOff|MpeModeOn)"
                r"|OutDevicePrefs\[\d+\]\.(?:TrackOnOff|SyncOnOff|RemoteOnOff))"), _boolean,
     "SongAgent.MidiIO.Preferences.InDevicePrefs[i].{TrackOnOff, SyncOnOff, RemoteOnOff, MpeModeOn} and "
     "OutDevicePrefs[i].{TrackOnOff, SyncOnOff, RemoteOnOff}: true/false"),
    (re.compile(r"GuiScalingFactor"), _gui_scale, "GuiScalingFactor: 50 to 200 (percent)"),
]
ALLOWED_HELP = "\n".join("- " + text for _, _, text in ALLOWED)


def _checked(path: Any, value: Any) -> Any:
    for pattern, check, _ in ALLOWED:
        if isinstance(path, str) and pattern.fullmatch(path):
            try:
                return check(value)
            except ValueError as error:
                raise PrefsWriteError("%s %s" % (path, error)) from None
    raise PrefsWriteError("%r is not in the list of preferences that can be written:\n%s" % (path, ALLOWED_HELP))


# -- plan and apply ---------------------------------------------------------------

def _plan(data: bytes, changes: Any) -> tuple[bytes, list[dict]]:
    """``(new_bytes, report)``; raises PrefsWriteError unless every change is safe."""
    if not isinstance(changes, dict) or not 1 <= len(changes) <= MAX_CHANGES:
        raise PrefsWriteError("changes must be an object with 1 to %d preferences" % MAX_CHANGES)
    wanted = {path: _checked(path, value) for path, value in changes.items()}
    try:
        raw = lp.parse_raw(data)
    except lp.PrefsFormatError as error:
        raise PrefsWriteError(str(error)) from error
    if not raw.complete or raw.problems:
        raise PrefsWriteError("the preferences file has parts this tool does not understand; nothing written")
    if encode(raw) != data:
        raise PrefsWriteError("the preferences file does not encode back to the same bytes; nothing written")
    leaves = {leaf.path: leaf for leaf in iter_raw_leaves(raw)}
    missing = [path for path in wanted if path not in leaves]
    if missing:
        raise PrefsWriteError("not in this preferences file: " + ", ".join(missing))
    types = sorted({name for path in wanted for name in leaves[path].types})
    compatibility = lp.schema_compatibility(raw.schema, types)
    if compatibility["known_as"] is None:
        raise PrefsWriteError(
            "this Live version stores these preferences differently from the known ones "
            "(changed: %s; missing: %s; unverified: %s); nothing written" % tuple(
                ", ".join(compatibility[key]) or "-"
                for key in ("changed_types", "missing_types", "unverified_types")))
    report, old = [], {}
    for path, value in wanted.items():
        leaf = leaves[path]
        if type(leaf.value) is not type(value):
            raise PrefsWriteError("%s holds an unexpected kind of value; nothing written" % path)
        entry = {"path": path, "from": leaf.value, "to": value, "changed": leaf.value != value}
        port = re.match(r"(.*DevicePrefs\[\d+\])\.", path)
        if port and port.group(1) + ".Name" in leaves:
            entry["port"] = leaves[port.group(1) + ".Name"].value
        report.append(entry)
        old[path] = leaf.value
        leaf.holder.fields[leaf.field] = value
    new = encode(raw)
    # Undoing the changes in what was encoded must give the original file back.
    check = lp.parse_raw(new)
    again = {leaf.path: leaf for leaf in iter_raw_leaves(check)} if check.complete else {}
    if any(path not in again or again[path].value != value for path, value in wanted.items()):
        raise PrefsWriteError("the new file does not read back with the requested values; nothing written")
    for path, value in old.items():
        again[path].holder.fields[again[path].field] = value
    if encode(check) != data:
        raise PrefsWriteError("the new file would change more than what was asked; nothing written")
    return new, report


def set_preferences(changes: Any, dry_run: bool = True, version: Optional[str] = None, *,
                    path: Union[str, Path, None] = None, live_check: Optional[bw.LiveCheck] = None,
                    root: Union[str, Path, None] = None, now: Optional[datetime.datetime] = None) -> dict:
    cfg = Path(path) if path is not None else lp.find_preferences_file(version)
    if not dry_run:
        bw.ensure_live_closed(live_check)
    data = lp.read_preferences_bytes(cfg)
    new, report = _plan(data, changes)
    result = {"file": str(cfg), "live_version": lp.live_version_of(cfg), "dry_run": dry_run,
              "written": False, "changes": report}
    if dry_run:
        result["live_running"] = bw._running(live_check)
        result["note"] = "Nothing written. Close Live and run again with dry_run=false."
        return result
    if new == data:
        result["note"] = "Every preference already has that value; nothing written."
        return result
    backup = bw.create_backup([cfg], "set_live_preferences", root=root, now=now, prefix=BACKUP_PREFIX)
    result["backup_dir"] = str(backup)
    bw.ensure_live_closed(live_check)
    if cfg.read_bytes() != data:
        raise PrefsWriteError("the preferences file changed meanwhile; nothing written")
    try:
        bw.atomic_write_bytes(cfg, new)
    except BaseException:
        if not cfg.is_file() or cfg.read_bytes() != data:
            bw.atomic_write_bytes(cfg, data)
        raise
    result.update(written=True, note="Written and read back. Open Live to use it; undo with "
                                     "restore_live_preferences and this backup_dir (Live closed).")
    return result


def restore_preferences(backup_dir: Union[str, Path], dry_run: bool = True, *,
                        live_check: Optional[bw.LiveCheck] = None, root: Union[str, Path, None] = None,
                        base_dir: Union[str, Path, None] = None) -> dict:
    """Put the Preferences.cfg of a ``preferencias-*`` backup back (Live must be closed)."""
    base = Path(root) if root else bw.backup_root()
    folder = Path(backup_dir)
    if not folder.is_dir() or base.resolve() != folder.resolve().parent \
            or not folder.name.startswith(BACKUP_PREFIX + "-"):
        raise PrefsWriteError("not a preferences backup folder under %s: %s" % (base, folder))
    files = bw._read_manifest(folder)["files"]
    if len(files) != 1 or not isinstance(files[0], dict) or files[0].get("name") != PREFS_NAME:
        raise PrefsWriteError("%s is not a preferences backup" % folder)
    target = Path(str(files[0].get("original")))
    ableton = lp._ableton_dir(base_dir).resolve()
    if target.name != PREFS_NAME or target.resolve().parent.parent.parent != ableton \
            or lp.live_version_of(target) is None:
        raise PrefsWriteError("the backup points outside Live's preferences: %s" % target)
    data = (folder / PREFS_NAME).read_bytes()
    if bw._sha256(data) != files[0].get("sha256") or not lp.parse_raw(data).complete:
        raise PrefsWriteError("the backup copy does not match its manifest; nothing written")
    same = target.is_file() and target.read_bytes() == data
    result = {"file": str(target), "backup_dir": str(folder), "dry_run": dry_run,
              "differs": not same, "restored": False}
    if dry_run:
        result.update(live_running=bw._running(live_check),
                      note="Nothing written. The restore puts back ALL preferences of that backup.")
        return result
    bw.ensure_live_closed(live_check)
    if same:
        result["note"] = "The file is already identical to the backup."
        return result
    if target.is_file():
        result["safety_backup"] = str(bw.create_backup(
            [target], "before restoring %s" % folder.name, root=root, prefix=BACKUP_PREFIX))
    bw.atomic_write_bytes(target, data)
    result.update(restored=True, note="Restored and read back.")
    return result
