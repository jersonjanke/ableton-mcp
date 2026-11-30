"""Read-only search of Arturia factory presets by type, character and text (offline).

Port of the ``buscar-presets.py`` helper of the ableton-live skill. Source: the
preset index that Arturia's plugins keep, ``db.db3`` (``C:\\ProgramData\\Arturia\\
Presets`` on Windows, ``/Library/Arturia/Presets`` on macOS, untested), opened with
``mode=ro``. It holds ~21k presets with type, subtype, characteristics and comment.

Only products that Live can load are searched: Arturia instruments are matched to the
Arturia plugins in Live's plugin scan (``Live-plugins-*.db``) by name, allowing the
``V``/``V<version>`` suffix Arturia adds to plugin names (db "ARP 2600" version 3 ->
plugin "ARP 2600 V3", db "CZ" -> plugin "CZ V"). An installed product with no entry in
``db.db3`` but with a folder under ``Presets`` (e.g. OP-Xa V) is read from its preset
files' text header instead. When an older and a newer generation of a product are both
installed (CS-80 V3 and V4), the older one is skipped unless named in ``product``.

Scoring, as in the original helper: +1 per requested characteristic the preset has,
+1 per ``text`` word found in its name or comment, +0.5 when Arturia features it.
Plugins are ranked by the sum of their three best scores, then by number of matches.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from .live_library import (
    LibraryDataError,
    connect_readonly,
    find_plugins_db,
    normalize,
    read_installed_plugins,
)

MAX_LIMIT = 100
PER_PLUGIN = 5
MAX_PLUGIN_SUMMARY = 20
COMMENT_CHARS = 160
_HEADER_BYTES = 4000

# Portuguese shortcuts -> Arturia characteristic names (they can be mixed with the
# original English names).
CHARACTER_ALIASES = {
    "cristalino": "Bright,Glassy,Clean,Airy", "brilhante": "Bright,Sharp", "limpo": "Clean,Natural,Dry",
    "quente": "Warm,Mellow", "suave": "Soft,Mellow,Quiet", "escuro": "Dark,Deep", "grave": "Deep",
    "agressivo": "Aggressive,Hard,Harsh,Distorted", "sujo": "Dirty,Grit,Distorted,Overdrive",
    "vintage": "60s,70s,80s,Vintage Factory,Classic", "retro": "70s,80s,Classic",
    "oitentista": "80s,Synthwave", "cyberpunk": "Dark,80s,Synthwave,Cinematic",
    "gigante": "Huge,Layered", "etereo": "Airy,Atmospheric,Ambient,Evolving", "triste": "Sad,Melodic",
    "natural": "Natural,Acoustic", "lofi": "Lo-Fi,Lofi", "cinematografico": "Cinematic,Soundtrack,Huge",
    "rock": "Rock,Pop/Rock,Heavy Metal", "metal": "Heavy Metal,Aggressive", "funk": "Funk,Funky",
    "pop": "Pop,Pop/Rock", "jazz": "Jazz/Blues", "percussivo": "Transient,Short,Punchy",
    "evolutivo": "Evolving,Textural,Slow Attack", "curto": "Short,Stab", "longo": "Long,Long Release",
}
# Renamed successors that the "same name, higher V" rule cannot see.
KNOWN_SUCCESSORS = {"OB-Xa V": ("OP-Xa V",), "Prophet V3": ("Prophet-5 V", "Prophet-VS V")}
_REQUIRED_TABLES = ("Preset_Id", "Instruments", "Types_V2", "Subtypes_V2", "Characteristics",
                    "Preset_Characteristics", "Featured")
_SKIPPED_EXTENSIONS = (".xml", ".json", ".db3", ".exe")


def arturia_presets_dir() -> Path:
    if sys.platform == "darwin":
        return Path("/Library/Arturia/Presets")
    return Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "Arturia" / "Presets"


def find_arturia_db(path: Path | str | None = None) -> Path:
    db = Path(path) if path else arturia_presets_dir() / "db.db3"
    if not db.is_file():
        raise LibraryDataError(
            f"Arturia preset database not found: {db}. It is created by Arturia's plugins "
            "(open one Arturia instrument once) or by Arturia Software Center.")
    return db


def installed_arturia_names(plugins_db: Path | str | None = None) -> list[str]:
    """Names of Arturia plugins in Live's last scan (VST2/VST3 merged)."""
    scan = read_installed_plugins(plugins_db or find_plugins_db())
    return sorted({p["name"] for p in scan["plugins"]
                   if p["enabled"] and normalize(p["vendor"]) == "arturia"}, key=normalize)


# ---------------------------------------------------------------------------
# Products: db instruments -> Live plugin names, legacy generations
# ---------------------------------------------------------------------------

def map_instruments(instruments: Iterable[tuple[int, str, str]],
                    installed: list[str] | None) -> dict[int, str]:
    """db instrument key -> Live plugin name (only installed ones when known)."""
    if installed is None:
        return {key: name for key, name, _ in instruments}
    by_norm = {normalize(name): name for name in installed}
    mapping = {}
    for key, name, version in instruments:
        for candidate in (name, f"{name} V{version}", f"{name} V"):
            live = by_norm.get(normalize(candidate))
            if live:
                mapping[key] = live
                break
    return mapping


def _generation(name: str) -> tuple[str, int]:
    match = re.match(r"^(.*?)\s+V(\d*)$", name.strip(), re.IGNORECASE)
    if not match:
        return normalize(name), 0
    return normalize(match.group(1)), int(match.group(2) or 1)


def legacy_products(names: Iterable[str]) -> set[str]:
    """Older generations shadowed by an installed newer one (CS-80 V3 by CS-80 V4)."""
    names = set(names)
    newest: dict[str, int] = {}
    for name in names:
        base, version = _generation(name)
        newest[base] = max(newest.get(base, 0), version)
    legacy = {name for name in names if _generation(name)[1] < newest[_generation(name)[0]]}
    present = {normalize(name) for name in names}
    for old, successors in KNOWN_SUCCESSORS.items():
        if normalize(old) in present and any(normalize(s) in present for s in successors):
            legacy.update(name for name in names if normalize(name) == normalize(old))
    return legacy


# ---------------------------------------------------------------------------
# Presets stored only as files (products missing from db.db3)
# ---------------------------------------------------------------------------

def _header_field(header: str, key: str) -> str:
    match = re.search(r"(?:^| )%d %s (\d+) " % (len(key), re.escape(key)), header)
    return header[match.end():match.end() + int(match.group(1))] if match else ""


def _as_text(raw: str) -> str:
    return raw.encode("latin-1").decode("utf-8", "replace")


def read_preset_files(folder: Path) -> Iterable[tuple[str, str, str, list[str], str, str]]:
    """(name, type, subtype, characteristics, comment, path) from preset file headers.

    The files are boost::serialization text archives: length-prefixed strings
    ("4 Type 4 Keys"), characteristics as "Characteristics,A;Genres,B|C;", and the
    comment as the length-prefixed string just before the save timestamp. Headers are
    decoded as latin-1 so the byte lengths line up, then each field as UTF-8.
    Tutorial folders are skipped.
    """
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d.lower() != "tutorials")
        for file_name in sorted(files):
            if file_name.lower().endswith(_SKIPPED_EXTENSIONS):
                continue
            path = os.path.join(root, file_name)
            try:
                with open(path, "rb") as handle:
                    header = handle.read(_HEADER_BYTES).decode("latin-1")
            except OSError:
                continue
            if "serialization::archive" not in header:
                continue
            characteristics = []
            for group in _header_field(header, "Characteristics").split(";"):
                if "," in group:
                    characteristics += [_as_text(c) for c in group.split(",", 1)[1].split("|") if c]
            comment = ""
            stamp = re.search(r" \d{9,10} \d+ [\d.]+ ", header)
            if stamp:
                before = header[:stamp.start()]
                for match in re.finditer(r" (\d+) ", before):
                    if len(before) - match.end() == int(match.group(1)):
                        comment = _as_text(before[match.end():])
                        break
            yield (file_name, _as_text(_header_field(header, "Type")),
                   _as_text(_header_field(header, "Subtype")), characteristics, comment, path)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def _split(value: str) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _singular(text: str) -> str:
    return text[:-1] if len(text) > 3 and text.endswith("s") and not text.endswith("ss") else text


def _is_sequence(type_text: str) -> bool:
    return any(token.startswith(("arp", "sequen")) for token in re.findall(r"[a-z]+", type_text))


def _select_products(requested: str, available: list[str]) -> tuple[set[str], list[str]]:
    selected: set[str] = set()
    unknown = []
    for token in _split(requested):
        wanted = normalize(token)
        exact = {name for name in available if normalize(name) == wanted}
        partial = exact or {name for name in available if wanted in normalize(name)}
        if partial:
            selected |= partial
        else:
            unknown.append(token)
    return selected, unknown


def search_presets(text: str = "", preset_type: str = "", character: str = "", product: str = "",
                   limit: int = 20, *, db_path: Path | str | None = None,
                   installed: list[str] | None | str = "auto",
                   check_files: bool = True) -> dict[str, Any]:
    """Rank Arturia presets for installed products.

    ``installed`` is "auto" (read Live's plugin scan), a list of Live plugin names, or
    ``None`` to search every product in the database.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}")
    warnings: list[str] = []
    db = find_arturia_db(db_path)
    if installed == "auto":
        try:
            installed = installed_arturia_names()
        except LibraryDataError as error:
            installed = None
            warnings.append(f"Not limited to installed plugins ({error})")
        if installed == []:
            installed = None
            warnings.append("No Arturia plugin in Live's plugin scan; searching every product in db.db3")

    connection = connect_readonly(db)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        missing = [table for table in _REQUIRED_TABLES if table not in tables]
        if missing:
            raise LibraryDataError(f"{db.name}: missing tables {', '.join(missing)}; unsupported layout")
        query = lambda sql, params=(): connection.execute(sql, params).fetchall()  # noqa: E731
        instruments = query("SELECT key_id, name, version FROM Instruments")
        mapping = map_instruments(instruments, installed)

        # Installed products absent from db.db3 but with preset files on disk.
        file_products: dict[str, Path] = {}
        if installed is not None:
            mapped = {normalize(name) for name in mapping.values()}
            folders = {normalize(child.name): child for child in db.parent.iterdir() if child.is_dir()}
            for name in installed:
                if normalize(name) not in mapped and normalize(name) in folders:
                    file_products[name] = folders[normalize(name)]

        available = sorted(set(mapping.values()) | set(file_products), key=normalize)
        if not available:
            raise LibraryDataError("No searchable Arturia product: none of the installed Arturia "
                                   "plugins has presets in db.db3 or a preset folder")
        legacy = legacy_products(available)
        if product:
            selected, unknown = _select_products(product, available)
            if not selected:
                raise ValueError(f"No Arturia product matches {product!r}. Available: {', '.join(available)}")
            if unknown:
                warnings.append(f"Unknown products ignored: {', '.join(unknown)}")
        else:
            selected = set(available) - legacy
        keys = [key for key, name in mapping.items() if name in selected]

        type_names = {_singular(normalize(name)) for (name,) in query("SELECT name FROM Types_V2")}
        wanted_type = normalize(preset_type)
        exact_type = bool(wanted_type) and _singular(wanted_type) in type_names

        characteristics: list[str] = []
        for token in _split(character):
            characteristics += _split(CHARACTER_ALIASES.get(normalize(token), token))
        wanted_chars = {normalize(c) for c in characteristics}
        known_chars = {normalize(name) for (name,) in query("SELECT name FROM Characteristics")}
        unknown_chars = sorted(c for c in characteristics if normalize(c) not in known_chars)
        if unknown_chars:
            warnings.append(f"Characteristics not in Arturia's list: {', '.join(unknown_chars)}")
        words = [normalize(word) for word in (text or "").split() if word.strip()]

        rows: list[tuple[Any, str, str, str, str, str, str]] = []
        preset_chars: dict[Any, list[str]] = defaultdict(list)
        featured: set[Any] = set()
        if keys:
            marks = ",".join("?" * len(keys))
            rows = [(key, name, mapping[instrument], t, s, comment or "", path) for
                    key, name, instrument, t, s, comment, path in query(
                        "SELECT p.key_id, p.name, p.instrument_key, coalesce(t.name, ''), coalesce(s.name, ''), "
                        "p.comment, p.file_path FROM Preset_Id AS p "
                        "LEFT JOIN Types_V2 AS t ON t.key_id = p.type_v2 "
                        "LEFT JOIN Subtypes_V2 AS s ON s.key_id = p.subtype_v2 "
                        f"WHERE p.instrument_key IN ({marks})", keys)]
            for key, name in query(
                    "SELECT pc.preset_key, c.name FROM Preset_Characteristics AS pc "
                    "JOIN Characteristics AS c ON c.key_id = pc.characteristic_key "
                    "JOIN Preset_Id AS p ON p.key_id = pc.preset_key "
                    f"WHERE p.instrument_key IN ({marks})", keys):
                preset_chars[key].append(name)
            featured = {key for (key,) in query("SELECT preset_key FROM Featured")}
        type_list = sorted({t for _, _, _, t, _, _, _ in rows if t}, key=normalize)
    except sqlite3.Error as error:
        raise LibraryDataError(f"Could not read {db.name}: {error}") from error
    finally:
        connection.close()

    for live_name, folder in file_products.items():
        if live_name not in selected:
            continue
        for name, t, s, chars, comment, path in read_preset_files(folder):
            preset_chars[path] = chars
            rows.append((path, name, live_name, t, s, comment, path))

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for key, name, plugin, type_name, subtype, comment, path in rows:
        type_text = normalize(f"{type_name} {subtype}")
        if wanted_type:
            if exact_type:
                if _singular(wanted_type) not in (_singular(normalize(type_name)), _singular(normalize(subtype))):
                    continue
            elif wanted_type not in type_text:
                continue
        elif _is_sequence(type_text):
            continue
        chars = preset_chars.get(key, [])
        matched = [c for c in chars if normalize(c) in wanted_chars]
        if wanted_chars and not matched:
            continue
        haystack = normalize(f"{name} {comment}")
        hits = sum(1 for word in words if word in haystack)
        if words and not hits:
            continue
        if check_files and not os.path.exists(path):
            continue
        score = len(matched) + hits + (0.5 if key in featured else 0)
        groups[plugin].append({"score": score, "name": name,
                               "type": f"{type_name}/{subtype}".strip("/"), "matched": matched,
                               "featured": key in featured, "comment": comment})

    def top3(entries):
        return sum(sorted((e["score"] for e in entries), reverse=True)[:3])

    ranking = sorted(groups.items(), key=lambda item: (-top3(item[1]), -len(item[1]), normalize(item[0])))
    per_plugin = limit if len(ranking) == 1 else min(PER_PLUGIN, limit)
    presets = []
    for plugin, entries in ranking:
        entries.sort(key=lambda e: (-e["score"], normalize(e["name"])))
        for entry in entries[:per_plugin]:
            if len(presets) >= limit:
                break
            item = {"plugin": plugin, "name": entry["name"], "type": entry["type"], "score": entry["score"]}
            if entry["matched"]:
                item["matched"] = entry["matched"]
            if entry["featured"]:
                item["featured"] = True
            comment = " ".join(entry["comment"].split())
            if comment:
                item["comment"] = comment[:COMMENT_CHARS] + ("..." if len(comment) > COMMENT_CHARS else "")
            presets.append(item)
    total = sum(len(entries) for entries in groups.values())
    result: dict[str, Any] = {
        "source": str(db),
        "query": {"text": text, "type": preset_type, "characteristics": characteristics,
                  "type_match": ("exact" if exact_type else "contains") if wanted_type else None,
                  "products": sorted(selected, key=normalize) if product else None},
        "total_matches": total,
        "plugins": [{"plugin": plugin, "matches": len(entries), "best_score": entries[0]["score"]}
                    for plugin, entries in ranking[:MAX_PLUGIN_SUMMARY]],
        "presets": presets,
        "installed_filter": installed is not None,
        "notes": ("Load: open the plugin in Live and search the preset name in the plugin's own "
                  "preset browser (Live cannot pick a VST3 preset)."),
    }
    if legacy - selected:
        result["skipped_older_generations"] = sorted(legacy - selected, key=normalize)
    if not total:
        result["hint"] = ("Nothing matched: loosen the filters (fewer characteristics, another type). "
                          "Arturia types: " + ", ".join(type_list))
    if warnings:
        result["warnings"] = warnings
    return result
