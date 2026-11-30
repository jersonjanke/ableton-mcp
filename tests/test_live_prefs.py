"""Tests for the read-only Preferences.cfg decoder.

Every fixture is synthetic: a tiny encoder below writes bytes in the decoded
format (same grammar as live_prefs' module docstring). Round-tripping
encoder -> parser -> encoder also documents what a future writer must emit.
No real preferences file, or any part of one, is used here.
"""
import asyncio
import json
import os
import struct

import pytest

from MCP_Server import live_prefs as lp
from MCP_Server.live_prefs import (BLOB, BOOL, BYTES, FLOAT32, FLOAT64, INT32, INT64, POINT, RECT,
                                   STRING, RawCompound, RawContainer, RawItem)

# ---------------------------------------------------------------------------
# Synthetic encoder
# ---------------------------------------------------------------------------


def typeref(name):
    raw = name.encode("ascii")
    return b"\x00" + bytes([len(raw)]) + raw


def wstr(text):
    return struct.pack("<I", len(text)) + text.encode("utf-16-le", "surrogatepass")


class Encoder:
    """Writes a Preferences.cfg-shaped file from an ordered type table and a raw tree."""

    def __init__(self, types, root="LivePreferences", version=5, revision=0x2F57):
        self.types = dict(types)  # name -> list[(field, type)] or None for containers
        self.root, self.version, self.revision = root, version, revision

    @classmethod
    def from_schema(cls, schema):
        return cls({n: t.fields for n, t in schema.types.items()}, schema.root,
                   schema.format_version, schema.revision)

    def schema_bytes(self):
        out = bytearray(lp.MAGIC + bytes([self.version]) + struct.pack("<I", self.revision))
        out += typeref(self.root) + struct.pack("<I", len(self.types))
        for name, fields in self.types.items():
            out += typeref(name)
            if fields is None:
                out += struct.pack("<i", -1)
                continue
            out += struct.pack("<i", len(fields))
            for fname, ftype in fields:
                out += wstr(fname) + (bytes([ftype]) if isinstance(ftype, int) else typeref(ftype))
        return bytes(out)

    def primitive(self, code, value):
        if isinstance(value, (bytes, bytearray)) and code not in (BLOB, BYTES):
            return bytes(value)  # raw bytes for deliberately malformed fixtures
        if code == BOOL:
            return bytes([int(value)])
        if code == INT32:
            return struct.pack("<i", value)
        if code == FLOAT32:
            return struct.pack("<f", value)
        if code == FLOAT64:
            return struct.pack("<d", value)
        if code == INT64:
            return struct.pack("<q", value)
        if code == STRING:
            return wstr(value)
        if code == POINT:
            return struct.pack("<ii", *value)
        if code == RECT:
            return struct.pack("<iiii", *value)
        if code in (BLOB, BYTES):
            return struct.pack("<I", len(value)) + bytes(value)
        raise AssertionError("encoder has no rule for code 0x%02x" % code)

    def compound(self, node):
        out = bytearray()
        for fname, ftype in self.types[node.type]:
            value = node.fields[fname]
            if isinstance(ftype, int):
                out += self.primitive(ftype, value)
            elif self.types[ftype] is None:
                out += self.container(value)
            else:
                out += self.compound(value)
        return bytes(out)

    def container(self, node):
        out = bytearray(struct.pack("<I", node.next_id))
        for item in node.items:
            out += typeref(item.type) + struct.pack("<I", item.id) + self.compound(item.value)
        return bytes(out + b"\x00\x00")

    def encode(self, root_value):
        return self.schema_bytes() + self.compound(root_value)


def C(type_name, **fields):
    return RawCompound(type_name, dict(fields))


def L(type_name, *items, next_id=None):
    raw_items = [RawItem(value.type, oid, value) for oid, value in items]
    if next_id is None:
        next_id = max([oid for oid, _ in items], default=-1) + 1
    return RawContainer(type_name, next_id, raw_items)


def wrap(kind, value):
    return C(kind, Value=value)


SECRETS = ["fake.user@example.invalid", "id-SHOULD-NOT-LEAK", "md5-SHOULD-NOT-LEAK",
           "token-SHOULD-NOT-LEAK", "serial-SHOULD-NOT-LEAK"]
BLOB_SECRET = b"blob-SHOULD-NOT-LEAK"

# Names that look sensitive to a naive substring rule but are plain UI toggles in Live.
HARMLESS_NAMES = [
    "WrapKeyboardNavigation", "AreAutoKeywordsEnabled", "HorizKeywordsSizeManager", "KeyTreeViewState",
    "ComputerKeyboardIsEnabled", "MixerInSession", "SessionAutomationRecordingInArmedTracksOnly",
    "SessionCrossFade", "SessionIO", "SessionReturns", "SessionSends", "SessionShowOverView",
    "SessionTrackOptions", "SessionTrackPerformanceImpactMeter", "SessionVolume"]
SIZE_MANAGERS = {"HorizKeywordsSizeManager", "KeyTreeViewState"}
SECRET_FIELDS = {name: "%s-SHOULD-NOT-LEAK" % name.lower() for name in [
    "ApiKey", "LicenseKey", "SessionToken", "UserEmail", "AuthToken", "Password", "SessionId",
    "PrivateKeys", "AccessKey"]}
SECRETS += list(SECRET_FIELDS.values())

TYPES = {
    "List<Compound>": None,
    "Slot<Credentials>": None,
    "RemoteableBool": [("Value", BOOL)],
    "RemoteableInt": [("Value", INT32)],
    "RemoteableEnum": [("Value", INT32)],
    "RemoteableString": [("Value", STRING)],
    "RemoteableDouble": [("Value", FLOAT64)],
    "UserFloat": [("Value", FLOAT32)],
    "LivePreferences": [
        ("GuiScalingFactor", "UserFloat"), ("ShowAllFiles", BOOL), ("DocumentPath", STRING),
        ("PreferenceMembers", "List<Compound>"), ("ThemeSettings", "ThemeSettings"),
        ("WindowPos", POINT), ("WindowRect", RECT), ("SongAgent", "SongAgent")],
    "ThemeSettings": [("ThemeFileName", "RemoteableString"), ("Mode", "RemoteableEnum")],
    "SongPrefData": [
        ("ExclusiveArm", "RemoteableBool"), ("CountInInBars", "RemoteableEnum"),
        ("MetronomePreset", "RemoteableString"), ("RenderLength", "RemoteableDouble"),
        ("SessionVolume", "RemoteableBool"), ("ApiToken", STRING), ("LicenseSerial", INT32)],
    "AuthorizationsAndTrialPrefsModel": [("AuthenticationData", "Slot<Credentials>")],
    "MostlySecureCredentials": [("Id", STRING), ("Email", STRING), ("Md5OfSecret", STRING), ("Data", BLOB)],
    "List<FileRef>": None,
    "FileRef": [("Path", STRING), ("OriginalFileSize", INT64)],
    "RecentDocsList": [("RecentDocs", "List<FileRef>")],
    "SongAgent": [("Devices", "List<AudioDevice>"), ("MidiIn", "List<MidiInDevicePreferences>"),
                  ("Optional", "Slot<FileRef>")],
    "List<AudioDevice>": None,
    "AsioDevice": [("BufferSize", "UserFloat"), ("Mono", BYTES), ("AsioDeviceName", STRING)],
    "List<MidiInDevicePreferences>": None,
    "MidiInDevicePreferences": [("Name", "RemoteableString"), ("TrackOnOff", "RemoteableBool"),
                                ("SyncOnOff", "RemoteableBool"), ("RemoteOnOff", "RemoteableBool")],
    "Slot<FileRef>": None,
    "RemoteableSizeManager": [("Open", "RemoteableBool"), ("Size", "RemoteableInt")],
    "HarmlessPrefs": [(n, "RemoteableSizeManager" if n in SIZE_MANAGERS else "RemoteableBool")
                      for n in HARMLESS_NAMES],
    "SecretishPrefs": [(n, STRING) for n in SECRET_FIELDS],
}


def harmless_prefs():
    return C("HarmlessPrefs", **{
        n: C("RemoteableSizeManager", Open=wrap("RemoteableBool", True), Size=wrap("RemoteableInt", 7))
        if n in SIZE_MANAGERS else wrap("RemoteableBool", True) for n in HARMLESS_NAMES})


def song_prefs(**overrides):
    fields = dict(ExclusiveArm=wrap("RemoteableBool", True), CountInInBars=wrap("RemoteableEnum", 1),
                  MetronomePreset=wrap("RemoteableString", "Synthetic Click.adg"),
                  RenderLength=wrap("RemoteableDouble", 8.25), SessionVolume=wrap("RemoteableBool", True),
                  ApiToken=SECRETS[3], LicenseSerial=1234567)
    fields.update(overrides)
    return C("SongPrefData", **fields)


def midi_port(name, track, sync, remote):
    return C("MidiInDevicePreferences", Name=wrap("RemoteableString", name),
             TrackOnOff=wrap("RemoteableBool", track), SyncOnOff=wrap("RemoteableBool", sync),
             RemoteOnOff=wrap("RemoteableBool", remote))


def credentials(blob=BLOB_SECRET):
    return C("MostlySecureCredentials", Id=SECRETS[1], Email=SECRETS[0], Md5OfSecret=SECRETS[2], Data=blob)


def root_value(song=None, creds=None):
    members = L("List<Compound>",
                (0, song or song_prefs()),
                (1, C("AuthorizationsAndTrialPrefsModel",
                      AuthenticationData=L("Slot<Credentials>", (3, creds or credentials())))),
                (2, C("RecentDocsList", RecentDocs=L("List<FileRef>",
                                                     (7, C("FileRef", Path="C:/Sets/a.als", OriginalFileSize=2 ** 40)),
                                                     (5, C("FileRef", Path="C:/Sets/b.als", OriginalFileSize=0)),
                                                     next_id=9))),
                (3, harmless_prefs()),
                (4, C("SecretishPrefs", **SECRET_FIELDS)))
    agent = C("SongAgent",
              Devices=L("List<AudioDevice>",
                        (0, C("AsioDevice", BufferSize=wrap("UserFloat", 384.0), Mono=[1, 0, 1],
                              AsioDeviceName="Fake ASIO Driver"))),
              MidiIn=L("List<MidiInDevicePreferences>",
                       (0, midi_port("Computer Keyboard", True, False, False)),
                       (1, midi_port("Launchkey Fake MIDI", True, True, True))),
              Optional=L("Slot<FileRef>"))
    return C("LivePreferences", GuiScalingFactor=wrap("UserFloat", 1.1), ShowAllFiles=False,
             DocumentPath="C:/Sets", PreferenceMembers=members,
             ThemeSettings=C("ThemeSettings", ThemeFileName=wrap("RemoteableString", "Default Dark"),
                             Mode=wrap("RemoteableEnum", 1)),
             WindowPos=(12, -34), WindowRect=(1, 2, 300, 200), SongAgent=agent)


def build(types=TYPES, value=None, **kw):
    return Encoder(types, **kw).encode(value or root_value())


@pytest.fixture
def data():
    return build()


def assert_no_secret(text):
    for secret in SECRETS:
        assert secret not in text
        assert secret.encode("utf-16-le").hex() not in text
    assert BLOB_SECRET.decode() not in text
    assert BLOB_SECRET.hex() not in text


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------


def test_round_trip_is_byte_exact(data):
    raw = lp.parse_raw(data)
    assert raw.complete and not raw.problems and raw.end_offset == len(data)
    assert Encoder.from_schema(raw.schema).encode(raw.root) == data


def test_schema_and_header(data):
    raw = lp.parse_raw(data)
    assert (raw.schema.format_version, raw.schema.revision, raw.schema.root) == (5, 0x2F57, "LivePreferences")
    assert list(raw.schema.types) == list(TYPES)
    assert raw.schema.types["List<Compound>"].is_container
    assert raw.schema.types["UserFloat"].fields == [("Value", FLOAT32)]


def test_compact_values(data):
    result = lp.parse(data)
    assert result["complete"] is True and result["problems"] == []
    assert result["parsed_bytes"] == result["size"] == len(data)
    assert result["format"]["known_version"] is True
    v = result["values"]
    assert v["GuiScalingFactor"] == 1.1  # float32 shown with 7 significant digits
    assert v["ShowAllFiles"] is False and v["DocumentPath"] == "C:/Sets"
    assert v["WindowPos"] == [12, -34] and v["WindowRect"] == [1, 2, 300, 200]
    assert v["ThemeSettings"] == {"ThemeFileName": "Default Dark", "Mode": 1}
    song = v["PreferenceMembers"]["SongPrefData"]
    assert song["ExclusiveArm"] is True and song["CountInInBars"] == 1
    assert song["MetronomePreset"] == "Synthetic Click.adg" and song["RenderLength"] == 8.25
    docs = v["PreferenceMembers"]["RecentDocsList"]["RecentDocs"]
    assert docs == [{"Path": "C:/Sets/a.als", "OriginalFileSize": 2 ** 40},
                    {"Path": "C:/Sets/b.als", "OriginalFileSize": 0}]
    device = v["SongAgent"]["Devices"][0]
    assert device == {"@type": "AsioDevice", "BufferSize": 384.0, "Mono": [1, 0, 1],
                      "AsioDeviceName": "Fake ASIO Driver"}
    ports = v["SongAgent"]["MidiIn"]
    assert ports[1] == {"Name": "Launchkey Fake MIDI", "TrackOnOff": True, "SyncOnOff": True, "RemoteOnOff": True}
    assert v["SongAgent"]["Optional"] is None


def test_duplicate_member_types_get_suffixes():
    value = root_value()
    members = value.fields["PreferenceMembers"]
    members.items.append(RawItem("SongPrefData", 9, song_prefs(CountInInBars=wrap("RemoteableEnum", 2))))
    v = lp.parse(build(value=value))["values"]["PreferenceMembers"]
    assert v["SongPrefData"]["CountInInBars"] == 1 and v["SongPrefData#2"]["CountInInBars"] == 2


def test_nonfinite_floats_and_lone_surrogates_stay_json_safe():
    value = root_value()
    value.fields["GuiScalingFactor"] = wrap("UserFloat", float("inf"))
    value.fields["DocumentPath"] = "C:/bad\ud800name"
    data = build(value=value)
    result = lp.parse(data)
    assert result["values"]["GuiScalingFactor"] == "inf"
    assert result["values"]["DocumentPath"] == "C:/bad?name"
    lp.dumps(result).encode("utf-8")
    raw = lp.parse_raw(data)  # the raw tree keeps the exact code units for re-encoding
    assert Encoder.from_schema(raw.schema).encode(raw.root) == data


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_credentials_and_sensitive_names_are_masked(data):
    result = lp.parse(data)
    members = result["values"]["PreferenceMembers"]
    assert members["AuthorizationsAndTrialPrefsModel"] == "***"
    song = members["SongPrefData"]
    assert song["ApiToken"] == "***" and song["LicenseSerial"] == "***"
    assert members["SecretishPrefs"] == {name: "***" for name in SECRET_FIELDS}
    assert_no_secret(json.dumps(result))


def test_harmless_lookalike_names_stay_visible(data):
    members = lp.parse(data)["values"]["PreferenceMembers"]
    harmless = members["HarmlessPrefs"]
    assert list(harmless) == HARMLESS_NAMES
    for name in HARMLESS_NAMES:
        expected = {"Open": True, "Size": 7} if name in SIZE_MANAGERS else True
        assert harmless[name] == expected, name
    assert members["SongPrefData"]["SessionVolume"] is True


def test_anything_inside_credentials_slot_is_masked_whatever_its_name():
    types = dict(TYPES)
    types["PlainData"] = [("Volume", STRING), ("Enabled", BOOL), ("Blob", BLOB)]
    types["PlainHolder"] = [("Login", "Slot<Credentials>")]  # field name says nothing
    value = root_value()
    plain = C("PlainData", Volume=SECRETS[0], Enabled=True, Blob=BLOB_SECRET)
    value.fields["PreferenceMembers"].items.append(
        RawItem("PlainHolder", 5, C("PlainHolder", Login=L("Slot<Credentials>", (0, plain)))))
    data = build(types=types, value=value)
    result = lp.parse(data)
    assert result["complete"] and result["values"]["PreferenceMembers"]["PlainHolder"] == {"Login": "***"}
    assert_no_secret(json.dumps(result))
    # A decoding problem inside the slot never exposes its bytes either.
    at = data.rindex(SECRETS[0].encode("utf-16-le")) - 4  # the PlainData copy, not the Email one
    broken = lp.parse(data[:at] + struct.pack("<I", 0x7FFFFFFF) + data[at + 4:])
    assert broken["problems"][0] == {"unknown": "***", "offset": at,
                                     "reason": broken["problems"][0]["reason"]}


@pytest.mark.parametrize("name,masked", [
    ("ApiKey", True), ("APIKey", True), ("LicenseKey", True), ("PrivateKeys", True), ("AccessKey", True),
    ("AuthKey", True), ("SessionToken", True), ("SessionId", True), ("SessionID", True),
    ("SessionCookie", True), ("UserEmail", True), ("AuthToken", True), ("Password", True),
    ("Md5OfSecret", True), ("AuthenticationData", True), ("AuthorizationsAndTrialPrefsModel", True),
    ("Slot<Credentials>", True), ("MostlySecureCredentials", True), ("AccountName", True),
    ("SerialNumber", True), ("UnlockCode", True),
    ("Key", False), ("KeyTreeViewState", False), ("ComputerKeyboardIsEnabled", False),
    ("AreAutoKeywordsEnabled", False), ("Session", False), ("SessionIO", False), ("MixerInSession", False),
    ("SessionAutomationRecordingInArmedTracksOnly", False), ("LivePackId", False), ("MonoL", False),
    ("ScriptPrefs[0]", False), ("Author", False),
])
def test_sensitive_name_rule(name, masked):
    assert lp.is_sensitive_name(name) is masked


def test_search_and_query_never_leak(tmp_path, data):
    cfg = tmp_path / "Live 12.2.2" / "Preferences" / "Preferences.cfg"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(data)
    for pattern in ["", "Email", "Auth", "=example", "=SHOULD", "*Secret*", "Data"]:
        out = lp.dumps(lp.query_preferences(pattern, 2000, base_dir=tmp_path))
        assert_no_secret(out)
    hits = lp.search(lp.parse(data)["values"], "=SHOULD-NOT-LEAK")
    assert hits == []


def test_unknown_bytes_inside_credentials_are_masked():
    creds = C("MostlySecureCredentials", Id=SECRETS[1], Email=SECRETS[0], Md5OfSecret=SECRETS[2],
              Data=b"")
    data = build(value=root_value(creds=creds))
    raw = lp.parse_raw(data)
    # Corrupt the blob length so decoding stops inside the credential slot.
    blob_len_at = data.index(SECRETS[2].encode("utf-16-le")) + 2 * len(SECRETS[2])
    corrupted = data[:blob_len_at] + struct.pack("<I", 0x7FFFFFFF) + data[blob_len_at + 4:]
    result = lp.parse(corrupted)
    assert raw.complete and result["complete"] is False
    assert result["problems"][0]["unknown"] == "***"
    assert result["problems"][0]["offset"] == blob_len_at
    assert_no_secret(json.dumps(result))


# ---------------------------------------------------------------------------
# Robustness: report, never guess
# ---------------------------------------------------------------------------


def test_unknown_primitive_code_stops_with_offset():
    types = dict(TYPES)
    types["ThemeSettings"] = [("ThemeFileName", "RemoteableString"), ("Mystery", 0x7F), ("Mode", "RemoteableEnum")]
    value = root_value()
    value.fields["ThemeSettings"].fields["Mystery"] = b"\xde\xad\xbe\xef"
    data = build(types=types, value=value)
    result = lp.parse(data)
    assert result["complete"] is False
    problem = result["problems"][0]
    assert problem["offset"] == data.index(b"\xde\xad\xbe\xef")
    assert problem["unknown"].startswith("deadbeef") and "0x7f" in problem["reason"]
    v = result["values"]
    assert v["PreferenceMembers"]["SongPrefData"]["ExclusiveArm"] is True  # decoded before the stop
    assert v["ThemeSettings"] == {"ThemeFileName": "Default Dark"}
    assert "SongAgent" not in v


def test_invalid_bool_byte_is_reported_not_guessed():
    value = root_value()
    value.fields["ShowAllFiles"] = b"\x02"
    result = lp.parse(build(value=value))
    assert result["values"]["ShowAllFiles"]["unknown"].startswith("02")
    assert result["values"]["ThemeSettings"]["Mode"] == 1  # decoding continued
    assert result["complete"] is False and len(result["problems"]) == 1


def test_truncated_and_trailing_data(data):
    truncated = lp.parse(data[:-3])
    assert truncated["complete"] is False and "truncated" in truncated["problems"][0]["reason"]
    trailing = lp.parse(data + b"\x99\x98")
    assert trailing["complete"] is False
    assert trailing["problems"][0] == {"unknown": "9998", "offset": len(data),
                                       "reason": "trailing bytes after the root object"}


def test_item_type_missing_from_schema(data):
    types = dict(TYPES)
    del types["AsioDevice"]
    values = data[len(Encoder(TYPES).schema_bytes()):]
    raw = lp.parse_raw(Encoder(types).schema_bytes() + values)
    assert not raw.complete and "not in the schema" in raw.problems[0].reason
    assert raw.root.fields["SongAgent"].fields["Devices"].items == []


def test_bad_magic_and_garbage_schema(data):
    with pytest.raises(lp.PrefsFormatError):
        lp.parse(b"PK\x03\x04" + data[4:])
    with pytest.raises(lp.PrefsFormatError):
        lp.parse(data[:5])
    garbage = data[:9] + typeref("LivePreferences") + struct.pack("<I", 0xFFFFFFFF)
    result = lp.parse(garbage)
    assert result["complete"] is False and result["values"] is None
    assert "implausible" in result["problems"][0]["reason"]


def test_depth_limit(monkeypatch, data):
    monkeypatch.setattr(lp, "MAX_DEPTH", 2)
    result = lp.parse(data)
    assert result["complete"] is False and "nesting" in result["problems"][0]["reason"]


def test_container_item_limit(monkeypatch, data):
    monkeypatch.setattr(lp, "MAX_CONTAINER_ITEMS", 1)
    result = lp.parse(data)
    assert result["complete"] is False and "container items" in result["problems"][0]["reason"]


# ---------------------------------------------------------------------------
# Search and query
# ---------------------------------------------------------------------------


def test_search_patterns(data):
    tree = lp.parse(data)["values"]
    assert lp.search(tree, "exclusivearm") == [("PreferenceMembers.SongPrefData.ExclusiveArm", True)]
    names = lp.search(tree, "MidiIn*Name")
    assert [v for _, v in names] == ["Computer Keyboard", "Launchkey Fake MIDI"]
    assert len(lp.search(tree, "ExclusiveArm | CountIn")) == 2
    assert lp.search(tree, "=launchkey") == [("SongAgent.MidiIn[1].Name", "Launchkey Fake MIDI")]
    assert lp.search(tree, "MidiIn[1].SyncOnOff") == [("SongAgent.MidiIn[1].SyncOnOff", True)]
    assert len(lp.search(tree, "")) == len(list(lp.iter_leaves(tree)))
    assert len(lp.search(tree, "", limit=3)) == 3
    assert ("SongAgent.Devices[0].Mono", [1, 0, 1]) in lp.search(tree, "Mono")


def make_live_dirs(base, versions, data):
    for version in versions:
        cfg = base / ("Live %s" % version) / "Preferences" / "Preferences.cfg"
        cfg.parent.mkdir(parents=True)
        cfg.write_bytes(data)


def test_find_preferences_file(tmp_path, data, monkeypatch):
    make_live_dirs(tmp_path, ["12.0.5", "12.1.10", "12.2.2", "11.3.4"], data)
    (tmp_path / "Live 12.9.9" / "Preferences").mkdir(parents=True)  # no cfg -> ignored
    (tmp_path / "Live Reports").mkdir()
    pick = lambda v=None: lp.live_version_of(lp.find_preferences_file(v, base_dir=tmp_path))  # noqa: E731
    assert pick() == "12.2.2"
    assert pick("12.1") == "12.1.10"
    assert pick("12.0.5") == "12.0.5"
    with pytest.raises(FileNotFoundError):
        pick("12.3")
    for bad in ["../12", "12.2.2;rm", "x", "11.3.4"]:
        with pytest.raises(ValueError):
            pick(bad)
    monkeypatch.setenv("APPDATA", str(tmp_path.parent))
    with pytest.raises(FileNotFoundError):
        lp.find_preferences_file()
    monkeypatch.delenv("APPDATA")
    with pytest.raises(FileNotFoundError):
        lp.find_preferences_file()


def test_query_limits_and_shape(tmp_path, data):
    make_live_dirs(tmp_path, ["12.2.2"], data)
    cfg = tmp_path / "Live 12.2.2" / "Preferences" / "Preferences.cfg"
    before = (cfg.read_bytes(), os.stat(cfg).st_mtime_ns)
    out = lp.query_preferences("", 2, base_dir=tmp_path)
    assert out["returned"] == 2 and out["truncated"] is True and out["total_matches"] > 2
    assert out["live_version"] == "12.2.2" and out["complete"] is True and out["format_version"] == 5
    assert sum(out["sections"].values()) == out["total_matches"]
    assert "PreferenceMembers.SongPrefData" in out["sections"]
    one = lp.query_preferences("ExclusiveArm", 200, path=cfg)
    assert one["items"] == {"PreferenceMembers.SongPrefData.ExclusiveArm": True}
    assert "sections" not in one and one["truncated"] is False
    for bad in [0, 2001, True, 1.5]:
        with pytest.raises(ValueError):
            lp.query_preferences("", bad, base_dir=tmp_path)
    with pytest.raises(ValueError):
        lp.query_preferences("x" * 501, 10, base_dir=tmp_path)
    assert (cfg.read_bytes(), os.stat(cfg).st_mtime_ns) == before


def test_oversized_file_refused(tmp_path, monkeypatch, data):
    cfg = tmp_path / "Preferences.cfg"
    cfg.write_bytes(data)
    monkeypatch.setattr(lp, "MAX_FILE_BYTES", 16)
    with pytest.raises(ValueError, match="refusing"):
        lp.read_preferences_bytes(cfg)


# ---------------------------------------------------------------------------
# Schema fingerprints (future write guard)
# ---------------------------------------------------------------------------


def test_schema_hash_ignores_declaration_order_but_not_definitions(data):
    schema = lp.parse_raw(data).schema
    reordered = dict(reversed(list(TYPES.items())))
    assert lp.schema_hash(lp.parse_raw(build(types=reordered)).schema) == lp.schema_hash(schema)
    changed = dict(TYPES)
    changed["ThemeSettings"] = [("ThemeFileName", "RemoteableString"), ("Mode", "RemoteableInt")]
    other = lp.parse_raw(build(types=changed)).schema
    assert lp.schema_hash(other) != lp.schema_hash(schema)
    diff = {t for t, h in lp.type_hashes(other).items() if lp.type_hashes(schema)[t] != h}
    assert diff == {"ThemeSettings"}
    assert lp.schema_hash(lp.parse_raw(build(revision=1)).schema) != lp.schema_hash(schema)


def test_schema_compatibility(monkeypatch, data):
    schema = lp.parse_raw(data).schema
    hashes = lp.type_hashes(schema)
    table = {t: hashes[t] for t in ["LivePreferences", "SongPrefData", "ThemeSettings", "RemoteableBool"]}
    monkeypatch.setattr(lp, "KNOWN_TYPE_HASHES", {"fixture": table})
    assert lp.schema_compatibility(schema)["known_as"] == "fixture"
    assert lp.parse(data)["schema"]["compatibility"]["known_as"] == "fixture"
    changed = dict(TYPES)
    changed["SongPrefData"] = TYPES["SongPrefData"] + [("NewField", BOOL)]
    value = root_value(song=song_prefs(NewField=True))
    report = lp.schema_compatibility(lp.parse_raw(build(types=changed, value=value)).schema)
    assert report["known_as"] is None and report["changed_types"] == ["SongPrefData"]
    subset = lp.schema_compatibility(lp.parse_raw(build(types=changed, value=value)).schema,
                                     types=["ThemeSettings", "RemoteableBool"])
    assert subset["known_as"] == "fixture"
    unverified = lp.schema_compatibility(schema, types=["ThemeSettings", "AsioDevice"])
    assert unverified["known_as"] is None and unverified["unverified_types"] == ["AsioDevice"]
    assert lp.schema_compatibility(lp.parse_raw(build(version=6)).schema)["known_as"] is None


def test_known_table_covers_core_types():
    table = lp.KNOWN_TYPE_HASHES["12.2.2"]
    for core in ["LivePreferences", "SongPrefData", "MidiInDevicePreferences", "RemoteableBool"]:
        assert len(table[core]) == 12


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self, name=None, description=None):
        def decorator(fn):
            self.tools[name] = (fn, description)
            return fn
        return decorator


def test_tool_reads_offline(tmp_path, monkeypatch, data):
    from mcp.server.fastmcp.exceptions import ToolError
    from MCP_Server import tools_prefs
    make_live_dirs(tmp_path / "Ableton", ["12.1.10", "12.2.2"], data)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    fake = FakeMCP()
    tools_prefs.register(fake)
    tool, description = fake.tools["get_live_preferences"]
    assert "read" in description.lower() and "***" in description
    out = json.loads(asyncio.run(tool(filter="TrackOnOff", max_items=1)))
    assert out["live_version"] == "12.2.2" and out["returned"] == 1 and out["truncated"] is True
    out = json.loads(asyncio.run(tool(filter="ExclusiveArm", version="12.1")))
    assert out["live_version"] == "12.1.10" and list(out["items"].values()) == [True]
    with pytest.raises(ToolError):
        asyncio.run(tool(version="13"))
    with pytest.raises(ToolError):
        asyncio.run(tool(max_items=0))
    monkeypatch.setenv("APPDATA", str(tmp_path / "nowhere"))
    with pytest.raises(ToolError):
        asyncio.run(tool())


def test_tool_is_registered_on_server():
    import MCP_Server.server as server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "get_live_preferences" in names
