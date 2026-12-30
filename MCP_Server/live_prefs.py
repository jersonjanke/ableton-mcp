"""Read-only decoder for Ableton Live 12's binary ``Preferences.cfg``.

The format was reverse engineered from Live 12.0.2, 12.0.5, 12.1.10 and 12.2.2
files on Windows (see ``docs/formato-preferences-cfg.md``). Every byte of those
files is accounted for by the grammar below; there is no checksum, no length
field and no padding.

    file      := header root_type schema values
    header    := magic(ab 1e 56 78) u8:format_version(5) u32:schema_revision
    root_type := typeref                      (always "LivePreferences")
    schema    := u32:type_count typedef*
    typedef   := typeref i32:field_count field*   (field_count -1 = container)
    field     := u32:char_count utf16le:name ftype
    ftype     := u8:primitive_code | typeref
    typeref   := 00 u8:len ascii:name
    values    := compound(root_type)
    compound  := value(field) for each field, in schema order
    container := u32:next_id item* 00 00      (List<T> and Slot<T>)
    item      := typeref(concrete type) u32:object_id compound(concrete type)

Primitive codes: 0x10 bool (u8 0/1), 0x11 int32, 0x12 float32,
0x14 string (u32 char count + UTF-16LE), 0x15 point (2 x int32),
0x16 rect (4 x int32), 0x17 float64, 0x18 int64,
0x31 blob (u32 byte count + bytes; only seen in credentials, never decoded),
0x50 byte array (u32 count + bytes). All integers are little endian.

This module never writes anything. Values under ``Slot<Credentials>`` and
fields whose names look sensitive are masked as ``"***"`` in every output.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional, Union

MAGIC = b"\xab\x1e\x56\x78"
KNOWN_FORMAT_VERSIONS = frozenset({5})

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_DEPTH = 64
MAX_CONTAINER_ITEMS = 200_000
MAX_SCHEMA_TYPES = 10_000
MAX_SCHEMA_FIELDS = 10_000
MAX_QUERY_ITEMS = 2_000
UNKNOWN_HEX_BYTES = 16

BOOL, INT32, FLOAT32, STRING, POINT, RECT, FLOAT64, INT64, BLOB, BYTES = (
    0x10, 0x11, 0x12, 0x14, 0x15, 0x16, 0x17, 0x18, 0x31, 0x50)
PRIMITIVE_NAMES = {
    BOOL: "bool", INT32: "int32", FLOAT32: "float32", STRING: "string",
    POINT: "point", RECT: "rect", FLOAT64: "float64", INT64: "int64",
    BLOB: "blob", BYTES: "bytes",
}

MASK = "***"
# Masking works on CamelCase tokens (plural "s" accepted), so "Keyboard" or
# "SessionVolume" stay visible while "ApiKey" or "SessionId" are hidden.
_CAMEL_TOKEN = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_SENSITIVE_WORDS = frozenset({
    "credential", "token", "password", "secret", "email", "account", "serial", "unlock",
    "auth", "authorization", "authentication", "cookie"})
_KEY_PREFIXES = frozenset({"api", "license", "private", "access", "secret", "auth"})
_SESSION_SUFFIXES = frozenset({"id", "token", "cookie"})
_LIVE_DIR = re.compile(r"Live (\d+(?:\.\d+)*)")
_VERSION_ARG = re.compile(r"\d+(?:\.\d+){0,3}")

FieldType = Union[int, str]  # primitive code or type name


class PrefsFormatError(ValueError):
    """The data is not a Live preferences file this module understands."""


@dataclass
class TypeDef:
    name: str
    fields: Optional[list[tuple[str, FieldType]]]  # None marks a container type

    @property
    def is_container(self) -> bool:
        return self.fields is None


@dataclass
class Schema:
    format_version: int
    revision: int
    root: str
    types: dict[str, TypeDef]
    end_offset: int


@dataclass
class RawCompound:
    type: str
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class RawItem:
    type: str
    id: int
    value: RawCompound


@dataclass
class RawContainer:
    type: str
    next_id: int = 0
    items: list[RawItem] = field(default_factory=list)


@dataclass
class Unknown:
    """Bytes the decoder could not interpret; ``hex`` is masked when sensitive."""
    offset: int
    hex: str
    reason: str

    def as_dict(self) -> dict:
        return {"unknown": self.hex, "offset": self.offset, "reason": self.reason}


@dataclass
class RawPrefs:
    schema: Optional[Schema]
    root: Optional[RawCompound]
    size: int
    end_offset: int
    complete: bool
    problems: list[Unknown]


def camel_tokens(name: str) -> list[str]:
    """``"SessionIO"`` -> ``["session", "io"]``; ``"APIKey"`` -> ``["api", "key"]``."""
    return [t.lower() for t in _CAMEL_TOKEN.findall(name)]


def _is_word(token: str, words: frozenset) -> bool:
    return token in words or (token.endswith("s") and token[:-1] in words)


def is_sensitive_name(name: str) -> bool:
    """True for field/type names that may hold account or secret data.

    A token in _SENSITIVE_WORDS masks; "Key" masks only right after Api/License/
    Private/Access/Secret/Auth; "Session" only right before Id/Token/Cookie.
    """
    tokens = camel_tokens(name)
    for i, token in enumerate(tokens):
        if _is_word(token, _SENSITIVE_WORDS):
            return True
        if _is_word(token, frozenset({"key"})) and i and tokens[i - 1] in _KEY_PREFIXES:
            return True
        if token == "session" and i + 1 < len(tokens) and _is_word(tokens[i + 1], _SESSION_SUFFIXES):
            return True
    return False


def _is_sensitive_type(type_name: str) -> bool:
    # Covers Slot<Credentials>, MostlySecureCredentials and any other secret-named type.
    return is_sensitive_name(type_name)


class _Stop(Exception):
    def __init__(self, unknown: Unknown):
        super().__init__(unknown.reason)
        self.unknown = unknown


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.sensitive = 0  # >0 while decoding inside a masked subtree

    # -- error helpers -------------------------------------------------
    def unknown(self, offset: int, reason: str) -> Unknown:
        if self.sensitive:
            return Unknown(offset, MASK, reason)
        chunk = self.data[offset:offset + UNKNOWN_HEX_BYTES]
        return Unknown(offset, chunk.hex(), reason)

    def stop(self, offset: int, reason: str) -> _Stop:
        return _Stop(self.unknown(offset, reason))

    # -- scalar readers ------------------------------------------------
    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise self.stop(self.pos, "truncated: need %d bytes" % n)
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def unpack(self, fmt: str) -> Any:
        size = struct.calcsize(fmt)
        return struct.unpack(fmt, self.take(size))[0]

    def u8(self) -> int:
        return self.unpack("<B")

    def u32(self) -> int:
        return self.unpack("<I")

    def i32(self) -> int:
        return self.unpack("<i")

    def count(self, what: str, limit: int, unit: int = 1) -> int:
        start = self.pos
        n = self.u32()
        if n > limit or n * unit > len(self.data) - self.pos:
            raise self.stop(start, "implausible %s count %d" % (what, n))
        return n

    def utf16(self) -> str:
        n = self.count("string char", len(self.data), unit=2)
        return self.take(2 * n).decode("utf-16-le", "surrogatepass")

    def typeref(self) -> FieldType:
        """A primitive code, or ``""``/a type name when the code byte is 0."""
        code = self.u8()
        if code:
            return code
        start = self.pos
        raw = self.take(self.u8())
        try:
            return raw.decode("ascii")
        except UnicodeDecodeError:
            raise self.stop(start, "non-ASCII type name") from None


def _parse_schema(r: _Reader) -> Schema:
    if len(r.data) < 9 or r.data[:4] != MAGIC:
        raise PrefsFormatError("not a Live Preferences.cfg (bad magic)")
    r.pos = 4
    version = r.u8()
    revision = r.u32()
    start = r.pos
    root = r.typeref()
    if not isinstance(root, str) or not root:
        raise r.stop(start, "root type is not a named type")
    type_count = r.count("schema type", MAX_SCHEMA_TYPES)
    types: dict[str, TypeDef] = {}
    for _ in range(type_count):
        start = r.pos
        name = r.typeref()
        if not isinstance(name, str) or not name:
            raise r.stop(start, "schema entry without a type name")
        field_count = r.i32()
        if field_count == -1:
            types[name] = TypeDef(name, None)
            continue
        if not 0 <= field_count <= MAX_SCHEMA_FIELDS:
            raise r.stop(start, "implausible field count %d" % field_count)
        fields = []
        for _ in range(field_count):
            fname = r.utf16()
            start = r.pos
            ftype = r.typeref()
            if ftype == "":
                raise r.stop(start, "field %r has an empty type" % fname)
            fields.append((fname, ftype))
        types[name] = TypeDef(name, fields)
    return Schema(version, revision, root, types, r.pos)


class _ValueDecoder:
    def __init__(self, reader: _Reader, schema: Schema):
        self.r = reader
        self.schema = schema
        self.problems: list[Unknown] = []
        self.depth = 0

    def typedef(self, name: str, offset: int) -> TypeDef:
        tdef = self.schema.types.get(name)
        if tdef is None:
            raise self.r.stop(offset, "type %r is not in the schema" % name)
        return tdef

    def new_node(self, type_name: str, offset: int) -> Union[RawCompound, RawContainer]:
        if self.typedef(type_name, offset).is_container:
            return RawContainer(type_name)
        return RawCompound(type_name)

    def fill(self, node: Union[RawCompound, RawContainer]) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise self.r.stop(self.r.pos, "nesting deeper than %d" % MAX_DEPTH)
        sensitive = _is_sensitive_type(node.type)
        self.r.sensitive += sensitive
        if isinstance(node, RawContainer):
            self.fill_container(node)
        else:
            self.fill_compound(node)
        self.r.sensitive -= sensitive
        self.depth -= 1

    def fill_compound(self, node: RawCompound) -> None:
        tdef = self.typedef(node.type, self.r.pos)
        for fname, ftype in tdef.fields:
            sensitive = is_sensitive_name(fname)
            self.r.sensitive += sensitive
            if isinstance(ftype, int):
                node.fields[fname] = self.primitive(ftype)
            else:
                child = self.new_node(ftype, self.r.pos)
                node.fields[fname] = child  # attach first so partial data survives
                self.fill(child)
            self.r.sensitive -= sensitive

    def fill_container(self, node: RawContainer) -> None:
        node.next_id = self.r.u32()
        while True:
            start = self.r.pos
            concrete = self.r.typeref()
            if concrete == "":
                return
            if not isinstance(concrete, str):
                raise self.r.stop(start, "container item with type code 0x%02x" % concrete)
            if len(node.items) >= MAX_CONTAINER_ITEMS:
                raise self.r.stop(start, "more than %d container items" % MAX_CONTAINER_ITEMS)
            tdef = self.typedef(concrete, start)
            if tdef.is_container:
                raise self.r.stop(start, "container item of container type %r" % concrete)
            item = RawItem(concrete, self.r.u32(), RawCompound(concrete))
            node.items.append(item)
            self.fill(item.value)

    def primitive(self, code: int) -> Any:
        r = self.r
        start = r.pos
        if code == BOOL:
            b = r.u8()
            if b in (0, 1):
                return bool(b)
            problem = r.unknown(start, "bool byte is neither 0 nor 1")
            self.problems.append(problem)
            return problem
        if code == INT32:
            return r.i32()
        if code == FLOAT32:
            return r.unpack("<f")
        if code == FLOAT64:
            return r.unpack("<d")
        if code == INT64:
            return r.unpack("<q")
        if code == STRING:
            return r.utf16()
        if code == POINT:
            return (r.i32(), r.i32())
        if code == RECT:
            return (r.i32(), r.i32(), r.i32(), r.i32())
        if code in (BLOB, BYTES):
            n = r.count("byte array", len(r.data))
            chunk = r.take(n)
            return chunk if code == BLOB else list(chunk)
        raise r.stop(start, "unknown primitive type code 0x%02x" % code)


def parse_raw(data: bytes) -> RawPrefs:
    """Decode everything, keeping object ids and container metadata.

    Raises PrefsFormatError only when ``data`` is not a preferences file at all;
    anything not understood after the header is reported in ``problems`` and the
    partial tree decoded up to that point is returned.
    """
    data = bytes(data)
    reader = _Reader(data)
    try:
        schema = _parse_schema(reader)
    except _Stop as stop:
        return RawPrefs(None, None, len(data), reader.pos, False, [stop.unknown])
    decoder = _ValueDecoder(reader, schema)
    root = RawCompound(schema.root)
    complete = True
    try:
        decoder.typedef(schema.root, schema.end_offset)
        decoder.fill(root)
    except _Stop as stop:
        decoder.problems.append(stop.unknown)
        complete = False
    if complete and reader.pos < len(data):
        decoder.problems.append(reader.unknown(reader.pos, "trailing bytes after the root object"))
        complete = False
    if complete and decoder.problems:
        complete = False
    return RawPrefs(schema, root, len(data), reader.pos, complete, decoder.problems)


# -- schema fingerprints -------------------------------------------------

def _canonical_type(tdef: TypeDef) -> str:
    if tdef.fields is None:
        return "%s|container" % tdef.name
    parts = []
    for fname, ftype in tdef.fields:
        parts.append("%s:%s" % (fname, "#%02x" % ftype if isinstance(ftype, int) else ftype))
    return "%s|%d|%s" % (tdef.name, len(tdef.fields), ";".join(parts))


def type_hashes(schema: Schema) -> dict[str, str]:
    """Stable 12-hex-digit hash per type definition (name, field names/types, order)."""
    return {name: hashlib.sha256(_canonical_type(t).encode("utf-8")).hexdigest()[:12]
            for name, t in schema.types.items()}


def schema_hash(schema: Schema) -> str:
    """Hash of header version/revision plus every type definition.

    Independent of the order types are declared in. Note that Live only declares
    concrete types that occur in the data (e.g. AsioDevice), so two files from the
    same Live version can differ here; use ``schema_compatibility`` for write guards.
    """
    lines = ["v%d/r%d/root=%s" % (schema.format_version, schema.revision, schema.root)]
    lines += sorted(_canonical_type(t) for t in schema.types.values())
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]


# Core type definitions verified on Live 12.2.2 (Windows), i.e. the types a
# future writer would touch (song/record/theme/MIDI preferences and the value
# wrappers). A writer must refuse any field whose enclosing types do not match.
# 12.1.10 differs only in LivePreferences (no EnableGpuRendererEnum).
KNOWN_TYPE_HASHES: dict[str, dict[str, str]] = {
    "12.2.2": {
        "LivePreferences": "cffd08f4019a",
        "SongPrefData": "015ee8039161",
        "ThemeSettings": "877563a1530e",
        "SongAgent": "42dc027a69b5",
        "MidiIO": "dd936c2e7aeb",
        "MidiPreferences": "716971bc0edf",
        "MidiInDevicePreferences": "fe5b37fed5b2",
        "MidiOutDevicePreferences": "9510e2e95f95",
        "MidiRemoteScriptPreferences": "f25130acb6d4",
        "AudioInOut": "f1039bf4a1fc",
        "AudioInOutData": "75fcb7f8904a",
        "PrefAudioDevice": "3c894c37c8d7",
        "RecordManagerPrefs": "d9697b1be381",
        "PluginManager": "909ccaf0912f",
        "RemoteableBool": "ec43fd9298b8",
        "RemoteableInt": "b641c6b22e84",
        "RemoteableEnum": "75973e1dcaee",
        "RemoteableString": "311643d0ca04",
        "RemoteableFloat": "d8787176d6f0",
        "RemoteableDouble": "72c6c3b882ae",
        "UserFloat": "e9cbe9243988",
    },
}


def schema_compatibility(schema: Schema, types: Optional[list[str]] = None) -> dict:
    """Compare core type definitions with the known Live versions.

    ``types`` restricts the comparison (e.g. to the types enclosing one field).
    ``known_as`` is the matching version label, or None when anything differs.
    """
    hashes = type_hashes(schema)
    version_ok = schema.format_version in KNOWN_FORMAT_VERSIONS
    best = None
    for label, table in KNOWN_TYPE_HASHES.items():
        wanted = list(table) if types is None else list(dict.fromkeys(types))
        report = {
            "known_as": None,
            "compared_with": label,
            "changed_types": sorted(t for t in wanted if t in table and t in hashes and hashes[t] != table[t]),
            "missing_types": sorted(t for t in wanted if t in table and t not in hashes),
            "unverified_types": sorted(t for t in wanted if t not in table),
        }
        issues = len(report["changed_types"]) + len(report["missing_types"]) + len(report["unverified_types"])
        if version_ok and issues == 0:
            report["known_as"] = label
            return report
        if best is None or issues < best[0]:
            best = (issues, report)
    if best is None:
        return {"known_as": None, "compared_with": None, "changed_types": [],
                "missing_types": [], "unverified_types": sorted(types or [])}
    return best[1]


# -- compact, masked view ------------------------------------------------

def _scalar(value: Any) -> Any:
    if isinstance(value, Unknown):
        return value.as_dict()
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        return value
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:  # lone UTF-16 surrogates kept by parse_raw
            return value.encode("utf-8", "replace").decode("utf-8")
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"blob_bytes": len(value)}
    if isinstance(value, tuple):
        return list(value)
    return value


def _f32(value: Any) -> Any:
    if isinstance(value, float) and math.isfinite(value):
        return float("%.7g" % value)
    return _scalar(value)


class _Compactor:
    def __init__(self, schema: Schema):
        self.schema = schema

    def value(self, raw: Any, ftype: FieldType) -> Any:
        if isinstance(raw, RawCompound):
            return self.compound(raw)
        if isinstance(raw, RawContainer):
            return self.container(raw)
        if ftype == FLOAT32:
            return _f32(raw)
        return _scalar(raw)

    def compound(self, node: RawCompound) -> Any:
        if _is_sensitive_type(node.type):
            return MASK
        tdef = self.schema.types.get(node.type)
        fields = tdef.fields if tdef and tdef.fields is not None else []
        ftypes = dict(fields)
        if len(fields) == 1 and fields[0][0] == "Value" and "Value" in node.fields:
            return self.value(node.fields["Value"], fields[0][1])
        out = {}
        for fname, raw in node.fields.items():
            out[fname] = MASK if is_sensitive_name(fname) else self.value(raw, ftypes.get(fname))
        return out

    def item(self, item: RawItem, declared: str) -> Any:
        value = self.compound(item.value)
        if isinstance(value, dict) and item.type != declared:
            value = {"@type": item.type, **value}
        return value

    def container(self, node: RawContainer) -> Any:
        if _is_sensitive_type(node.type):
            return MASK
        declared = node.type[node.type.find("<") + 1:-1] if node.type.endswith(">") else ""
        if node.type == "List<Compound>":
            out: dict[str, Any] = {}
            for item in node.items:
                key = item.type
                n = 2
                while key in out:
                    key = "%s#%d" % (item.type, n)
                    n += 1
                out[key] = MASK if is_sensitive_name(item.type) else self.compound(item.value)
            return out
        items = [self.item(item, declared) for item in node.items]
        if node.type.startswith("Slot<"):
            if not items:
                return None
            return items[0] if len(items) == 1 else items
        return items


def compact(raw: RawPrefs) -> Optional[dict]:
    if raw.root is None or raw.schema is None:
        return None
    return _Compactor(raw.schema).compound(raw.root)


def parse(data: bytes) -> dict:
    """Decode a Preferences.cfg into a compact ``field -> value`` tree.

    Single-field ``Value`` wrappers (RemoteableBool, UserFloat...) are collapsed,
    ``PreferenceMembers`` is keyed by type name, credentials are masked.
    """
    raw = parse_raw(data)
    schema = raw.schema
    return {
        "format": {
            "magic": MAGIC.hex(),
            "version": schema.format_version if schema else None,
            "revision": schema.revision if schema else None,
            "root": schema.root if schema else None,
            "known_version": bool(schema and schema.format_version in KNOWN_FORMAT_VERSIONS),
        },
        "schema": {
            "types": len(schema.types) if schema else 0,
            "hash": schema_hash(schema) if schema else None,
            "compatibility": schema_compatibility(schema) if schema else None,
        },
        "size": raw.size,
        "parsed_bytes": raw.end_offset,
        "complete": raw.complete,
        "problems": [p.as_dict() for p in raw.problems],
        "values": compact(raw),
    }


# -- search --------------------------------------------------------------

def _is_leaf(value: Any) -> bool:
    if isinstance(value, dict):
        return not value or "unknown" in value and "offset" in value or "blob_bytes" in value
    if isinstance(value, list):
        return not value or all(not isinstance(v, (dict, list)) for v in value)
    return True


def iter_leaves(tree: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Yield ``(path, value)`` for every leaf, in file order."""
    if _is_leaf(tree):
        if prefix:
            yield prefix, tree
        return
    if isinstance(tree, dict):
        for key, value in tree.items():
            yield from iter_leaves(value, "%s.%s" % (prefix, key) if prefix else key)
    else:
        for i, value in enumerate(tree):
            yield from iter_leaves(value, "%s[%d]" % (prefix, i))


def _term_matcher(term: str):
    on_value = term.startswith("=")
    if on_value:
        term = term[1:]
    needle = term.lower()
    if "*" in needle or "?" in needle:
        pattern = "*%s*" % needle.replace("[", "[[]")
        match = lambda text: fnmatch.fnmatchcase(text.lower(), pattern)  # noqa: E731
    else:
        match = lambda text: needle in text.lower()  # noqa: E731
    if on_value:
        return lambda path, value: isinstance(value, str) and value != MASK and match(value)
    return lambda path, value: match(path)


def search(tree: Any, pattern: str = "", *, limit: Optional[int] = None) -> list[tuple[str, Any]]:
    """Leaves whose path matches ``pattern`` (case-insensitive).

    ``pattern`` is a substring or a glob (``*``/``?``) over the dotted path;
    ``|`` separates alternatives and a leading ``=`` matches string values
    instead of paths. An empty pattern matches every leaf.
    """
    terms = [t.strip() for t in (pattern or "").split("|") if t.strip()]
    matchers = [_term_matcher(t) for t in terms]
    out = []
    for path, value in iter_leaves(tree):
        if not matchers or any(m(path, value) for m in matchers):
            out.append((path, value))
            if limit is not None and len(out) >= limit:
                break
    return out


# -- files -----------------------------------------------------------------

def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split("."))


def _ableton_dir(base_dir: Optional[Union[str, Path]]) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise FileNotFoundError("APPDATA is not set; cannot locate Ableton preferences")
    return Path(appdata) / "Ableton"


def find_preferences_file(version: Optional[str] = None, *,
                          base_dir: Optional[Union[str, Path]] = None) -> Path:
    """Newest ``Live 12.*\\Preferences\\Preferences.cfg`` (or the requested version).

    ``version`` may be a prefix such as ``"12.1"`` (newest 12.1.x wins).
    """
    wanted: tuple[int, ...] = ()
    if version:
        version = version.strip()
        if not _VERSION_ARG.fullmatch(version):
            raise ValueError("version must look like 12.2.2 (digits and dots only)")
        wanted = _version_tuple(version)
        if wanted[0] != 12:
            raise ValueError("only Live 12 preferences are supported")
    base = _ableton_dir(base_dir)
    candidates = []
    if base.is_dir():
        for entry in base.iterdir():
            m = _LIVE_DIR.fullmatch(entry.name)
            if not m:
                continue
            ver = _version_tuple(m.group(1))
            if ver[0] != 12 or ver[:len(wanted)] != wanted:
                continue
            cfg = entry / "Preferences" / "Preferences.cfg"
            if cfg.is_file():
                candidates.append((ver, cfg))
    if not candidates:
        raise FileNotFoundError("no Live %s Preferences.cfg under %s" % (version or "12.*", base))
    return max(candidates)[1]


def live_version_of(path: Union[str, Path]) -> Optional[str]:
    m = _LIVE_DIR.fullmatch(Path(path).parent.parent.name)
    return m.group(1) if m else None


def read_preferences_bytes(path: Union[str, Path]) -> bytes:
    """Read the file in binary read-only mode, refusing oversized files."""
    path = Path(path)
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError("%s is %d bytes; refusing files over %d" % (path.name, size, MAX_FILE_BYTES))
    with open(path, "rb") as fh:
        data = fh.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("%s grew past %d bytes while reading" % (path.name, MAX_FILE_BYTES))
    return data


def _section_of(path: str) -> str:
    parts = re.split(r"[.\[]", path)
    if parts[0] in ("PreferenceMembers", "SongAgent") and len(parts) > 1:
        return "%s.%s" % (parts[0], parts[1])
    return parts[0]


def query_preferences(filter: str = "", max_items: int = 200, version: Optional[str] = None, *,
                      path: Optional[Union[str, Path]] = None,
                      base_dir: Optional[Union[str, Path]] = None) -> dict:
    """Offline, read-only lookup used by the ``get_live_preferences`` tool."""
    if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= MAX_QUERY_ITEMS:
        raise ValueError("max_items must be an integer between 1 and %d" % MAX_QUERY_ITEMS)
    if filter is None:
        filter = ""
    if not isinstance(filter, str) or len(filter) > 500:
        raise ValueError("filter must be a string of at most 500 characters")
    cfg = Path(path) if path is not None else find_preferences_file(version, base_dir=base_dir)
    parsed = parse(read_preferences_bytes(cfg))
    matches = search(parsed["values"] or {}, filter)
    result = {
        "file": str(cfg),
        "live_version": live_version_of(cfg),
        "complete": parsed["complete"],
        "schema_hash": parsed["schema"]["hash"],
        "schema_known_as": (parsed["schema"]["compatibility"] or {}).get("known_as"),
        "format_version": parsed["format"]["version"],
        "filter": filter,
        "total_matches": len(matches),
        "returned": min(len(matches), max_items),
        "truncated": len(matches) > max_items,
        "items": {p: v for p, v in matches[:max_items]},
    }
    if parsed["problems"]:
        result["problems"] = parsed["problems"]
    if not filter.strip():
        sections: dict[str, int] = {}
        for p, _ in matches:
            key = _section_of(p)
            sections[key] = sections.get(key, 0) + 1
        result["sections"] = sections
    return result


def dumps(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
