"""Browser organization writer (collections, labels, backup/restore), on synthetic fixtures only.

Library.cfg, Live-files db, Live-plugins db and the per-plugin .xmp sidecars are built in
tmp_path with the layout of Live 12.2 (Library.cfg: CRLF + tabs; db: WAL journal and an
FTS4 table whose tokenizer only Live has; .xmp: LF + spaces). The Live process check is
always injected; tasklist itself is only exercised with a fake ``subprocess.run``. No
user file is read or written.
"""
import asyncio
import hashlib
import json
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from MCP_Server import browser_writer as bw
from MCP_Server import live_library as lib
from MCP_Server import tools_organize

REAL_PROCESS_CHECK = bw.running_live_processes
REAL_SIDECAR_DIR = bw.sidecar_dir
PLUG = lib.PLUGIN_FILE_TYPE
FLDR = 0x666C6472  # 'fldr'
WAV = 0x7761762D  # 'wav-'
LIVE_OPEN = ["Ableton Live 12 Suite.exe"]
ARTURIA_SETTINGS = ('{"group":[{"data":"device"}],"filter":[{"kind":["device|preset|plugin"],'
                    '"arch":["vst2|vst3|au2|au3"],"keywords":["Creator|Arturia"]}],"sort":{"weight":"standard"}}')
ARTURIA_GROUP_RULE = '{"group":[{"keyword":"Creator","incl-not-matching":"groups"}],"sort":{"weight":"standard"}}'


def c(*indexes):
    """files.colors for a row in the given collections (bit 0 always set)."""
    return 1 | sum(1 << index for index in indexes)


def label_line(label_id, uri, name, enabled="true", settings="", group_rule="DEFAULT"):
    s_quote = "'" if '"' in settings else '"'
    g_quote = "'" if '"' in group_rule else '"'
    return (f'\t\t\t<LabelInfo Id="{label_id}" Uri="{uri}" DisplayName="{name}" IconName="" '
            f'Settings={s_quote}{settings}{s_quote} IsEnabled="{enabled}" GroupRule={g_quote}{group_rule}{g_quote} />')


COLLECTION_LINES = [
    label_line(100, "color:colors=1", "Uso frequente"),
    label_line(101, "color:colors=2", "Guitarra"),
    label_line(102, "color:colors=3", "Bateria &amp; Baixo"),
    label_line(103, "color:colors=4", "Teclas", enabled="false"),
    label_line(104, "color:colors=5", "Synths"),
    label_line(105, "color:colors=6", "Mix &amp; Master"),
    label_line(106, "color:colors=7", "FX"),
    label_line(107, "query:Everything", ""),
]
ARTURIA_LINE = label_line(108, "view:11111111-2222-4333-8444-555555555555", "Arturia",
                          settings=ARTURIA_SETTINGS, group_rule=ARTURIA_GROUP_RULE)
BUILTIN_LINES = [label_line(109, "view:X-Drums", ""), label_line(110, "view:X-Plugins", "", enabled="false")]


def library_cfg_bytes(label_lines):
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Ableton MajorVersion="5" MinorVersion="12.0_12203" SchemaChangeCount="3" Creator="Ableton Live 12.2.2" Revision="0">',
        "\t<ContentLibrary>",
        "\t\t<UserLibrary>",
        '\t\t\t<LibraryProject Id="0">',
        '\t\t\t\t<ProjectName Value="User Library" />',
        "\t\t\t</LibraryProject>",
        "\t\t</UserLibrary>",
        "\t\t<LabelInfos>",
        *label_lines,
        "\t\t</LabelInfos>",
        '\t\t<DefaultTemplateSet Value="C:/Users/test/Documents/Ableton/User Library/Templates/Padrão.als" />',
        "\t</ContentLibrary>",
        "</Ableton>",
    ]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


LIBRARY_CFG = library_cfg_bytes(COLLECTION_LINES + [ARTURIA_LINE] + BUILTIN_LINES)

FILES_SCHEMA = """
CREATE TABLE files (file_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, file_type INTEGER,
  subtype INTEGER DEFAULT 0, file_kind INTEGER DEFAULT 0, mod_date INTEGER, file_size INTEGER,
  aggr_id INTEGER, name TEXT, colors INTEGER DEFAULT 1, md_version INTEGER DEFAULT 0,
  scanner_version INTEGER DEFAULT 0, use_count INTEGER DEFAULT 0, place_id INTEGER NOT NULL DEFAULT 0,
  flags INTEGER DEFAULT 3, device_type INTEGER DEFAULT 0, device_arch INTEGER DEFAULT 0,
  device_id TEXT, edit_source TEXT, edit_date INTEGER, fe_version INTEGER DEFAULT 0);
CREATE INDEX idx_files_colors ON files (colors);
CREATE TABLE version (version INT, platform INT);
"""

# (file_id, parent_id, file_type, name, colors, use_count, flags, device_type, device_arch, device_id)
FILE_ROWS = [
    (10, 0, FLDR, "VST3", 1, 0, 3, 0, 0, None),
    (11, 0, FLDR, "VST2", 1, 0, 3, 0, 0, None),
    (12, 0, FLDR, "Samples", 1, 0, 3, 0, 0, None),
    (100, 10, PLUG, "AmpliTube 5", c(1, 2), 300, 3, 2, 16, "device:vst3:audiofx:a001"),
    (101, 10, PLUG, "TONEX", c(2), 16, 3, 2, 16, "device:vst3:audiofx:a002"),
    (102, 10, PLUG, "Archetype Gojira", c(), 5, 3, 2, 16, "device:vst3:audiofx:a003"),
    (103, 10, PLUG, "Archetype Nolly", c(2), 0, 3, 2, 16, "device:vst3:audiofx:a004"),
    (104, 11, PLUG, "Archetype Plini", c(), 2, 3, 2, 8, "device:vst:audiofx:5001?n=Archetype Plini"),
    (105, 10, PLUG, "EZdrummer 3", c(1, 3), 119, 3, 1, 16, "device:vst3:instr:a006"),
    (106, 11, PLUG, "EZdrummer 3", c(3), 7, 3, 1, 8, "device:vst:instr:6001?n=EZdrummer3"),
    (107, 10, PLUG, "Solid EQ", c(1, 6), 28, 3, 2, 16, "device:vst3:audiofx:a008"),
    (108, 10, PLUG, "Kontakt 7", c(), 18, 3, 1, 16, "device:vst3:instr:a009"),
    (109, 10, PLUG, "Twin Verb", c(7), 1, 3, 2, 16, "device:vst3:audiofx:a010"),
    (110, 10, PLUG, "Twin Verb", c(), 0, 3, 2, 16, "device:vst3:audiofx:a011"),
    (111, 10, PLUG, "Moved Comp", c(), 2, 3, 2, 16, "device:vst3:audiofx:a012"),
    (112, 11, PLUG, "Moved Comp", c(6), 40, 19, 2, 16, "device:vst3:audiofx:a012"),  # stale duplicate
    (113, 10, PLUG, "Pigments", c(5), 9, 3, 1, 16, "device:vst3:instr:a013"),
    (114, 10, PLUG, "Old Synth", c(1, 5), 50, 19, 1, 16, "device:vst3:instr:dead"),  # ghost
    (115, 11, PLUG, "Removed Amp", c(2) | 1 << 8, 3, 19, 2, 8, "device:vst:audiofx:7001?n=RemovedAmp"),  # ghost
    (116, 10, PLUG, "Unused Ghost", c(), 0, 19, 2, 16, "device:vst3:audiofx:beef"),  # ghost, no collection
    (200, 12, WAV, "Kick.wav", c(1, 3), 2, 3, 0, 0, None),
]

PLUGINS_SCHEMA = """
CREATE TABLE plugin_modules (module_id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, arch INTEGER DEFAULT 0,
  processor INTEGER DEFAULT 0, scanstate INTEGER DEFAULT 0, fingerprint TEXT);
CREATE TABLE plugins (plugin_id INTEGER PRIMARY KEY AUTOINCREMENT, module_id INTEGER DEFAULT 0,
  dev_identifier TEXT, name TEXT, vendor TEXT, version TEXT, sdk_version TEXT, flags INTEGER DEFAULT 0,
  scanstate INTEGER DEFAULT 0, subcategories TEXT, enabled INTEGER DEFAULT 0);
"""

# (dev_identifier, name, vendor, subcategories); module i+1 holds plugin i
PLUGIN_ROWS = [
    ("device:vst3:audiofx:a001", "AmpliTube 5", "IK Multimedia", "Fx"),
    ("device:vst3:audiofx:a002", "TONEX", "IK Multimedia", "Fx"),
    ("device:vst3:audiofx:a003", "Archetype Gojira", "Neural DSP", "Fx"),
    ("device:vst3:audiofx:a004", "Archetype Nolly", "Neural DSP", "Fx"),
    ("device:vst:audiofx:5001?n=Archetype Plini", "Archetype Plini", "Neural DSP", ""),
    ("device:vst3:instr:a006", "EZdrummer 3", "Toontrack", "Instrument"),
    ("device:vst:instr:6001?n=EZdrummer3", "EZdrummer 3", "Toontrack", ""),
    ("device:vst3:audiofx:a008", "Solid EQ", "Native Instruments", "Fx"),
    ("device:vst3:instr:a009", "Kontakt 7", "Native Instruments", "Instrument"),
    ("device:vst3:audiofx:a010", "Twin Verb", "Vendor One", "Fx"),
    ("device:vst3:audiofx:a011", "Twin Verb", "Vendor Two", "Fx"),
    ("device:vst3:audiofx:a012", "Moved Comp", "Acme", "Fx"),
    ("device:vst3:instr:a013", "Pigments", "Arturia", "Instrument"),
]


AMP, TONEX, SOLID, KONTAKT, PIGMENTS = ("device:vst3:audiofx:a001", "device:vst3:audiofx:a002",
                                        "device:vst3:audiofx:a008", "device:vst3:instr:a009", "device:vst3:instr:a013")
OLD_SYNTH, REMOVED_AMP, UNUSED_GHOST = ("device:vst3:instr:dead", "device:vst:audiofx:7001?n=RemovedAmp",
                                        "device:vst3:audiofx:beef")
ORPHAN = "device:vst3:audiofx:0ff0"

# device_id -> (bag, written by "Updated by Ableton Index"). Installed rows in a collection
# all have one (as on the real machine); Unused Ghost's db row is already clear (a db-only
# write that Live never re-applied to a ghost); ORPHAN matches no db row.
SIDECARS = {
    AMP: ([1, 2], True),
    TONEX: ([2], False),
    "device:vst3:audiofx:a004": ([2], False),  # Archetype Nolly
    "device:vst3:instr:a006": ([1, 3], False),  # EZdrummer 3 (VST3)
    "device:vst:instr:6001?n=EZdrummer3": ([3], False),  # EZdrummer 3 (VST2)
    SOLID: ([1, 6], True),
    "device:vst3:audiofx:a010": ([7], False),  # Twin Verb (Vendor One)
    PIGMENTS: ([5], False),
    OLD_SYNTH: ([1, 5], False),
    REMOVED_AMP: ([2], False),
    UNUSED_GHOST: ([4], False),
    ORPHAN: ([6], False),
}
_NAMES = uuid.UUID("12345678-1234-5678-1234-567812345678")  # Live's naming rule is unknown


def xmp_name(device_id):
    return f"{uuid.uuid5(_NAMES, device_id)}.xmp"


def xmp_bytes(device_id, bag, updated=False):
    """A sidecar exactly as Live 12.2.2 writes it (UTF-8, LF, spaces)."""
    lines = [
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 5.6.0">',
        '   <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">',
        '      <rdf:Description rdf:about=""',
        '            xmlns:dc="http://purl.org/dc/elements/1.1/"',
        '            xmlns:ablFR="https://ns.ableton.com/xmp/fs-resources/1.0/"',
        '            xmlns:xmp="http://ns.adobe.com/xap/1.0/">',
        "         <dc:format>application/vnd.ableton.plugin-device</dc:format>",
        "         <ablFR:resource>plugin</ablFR:resource>",
        "         <ablFR:platform>win</ablFR:platform>",
        f"         <ablFR:deviceId>{escape(device_id)}</ablFR:deviceId>",
        "         <ablFR:colors>",
        "            <rdf:Bag>",
        *[f"               <rdf:li>{index}</rdf:li>" for index in bag],
        "            </rdf:Bag>",
        "         </ablFR:colors>",
        f"         <xmp:CreatorTool>{'Updated by ' if updated else ''}Ableton Index 12.2.2</xmp:CreatorTool>",
        "         <xmp:CreateDate>2025-11-05T18:15:46-03:00</xmp:CreateDate>",
        *(["         <xmp:MetadataDate>2026-11-26T20:25:18-03:00</xmp:MetadataDate>"] if updated else []),
        "      </rdf:Description>",
        "   </rdf:RDF>",
        "</x:xmpmeta>",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def make_sidecars(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for device_id, (bag, updated) in SIDECARS.items():
        (folder / xmp_name(device_id)).write_bytes(xmp_bytes(device_id, bag, updated))
    return folder


def make_files_db(path, rows=FILE_ROWS):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=wal")
    connection.executescript(FILES_SCHEMA)
    connection.executemany(
        "INSERT INTO files (file_id, parent_id, file_type, name, colors, use_count, flags, device_type, "
        "device_arch, device_id) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    connection.execute("INSERT INTO version VALUES (12201, 1)")
    # Same shape as Live's: an FTS4 table whose tokenizer exists only inside Live.
    connection.execute('CREATE VIRTUAL TABLE search_aggregation USING fts4 (sys, tags, prefix="2,4,6")')
    connection.execute("INSERT INTO search_aggregation VALUES ('amplitube', 'amp')")
    connection.commit()
    connection.execute("PRAGMA writable_schema=ON")
    connection.execute("UPDATE sqlite_master SET sql = replace(sql, 'prefix', 'tokenize=AbletonTokenizer, prefix') "
                       "WHERE name = 'search_aggregation'")
    connection.commit()
    connection.close()
    return path


def make_plugins_db(path):
    connection = sqlite3.connect(path)
    connection.executescript(PLUGINS_SCHEMA)
    for number, (dev_id, name, vendor, sub) in enumerate(PLUGIN_ROWS, start=1):
        arch = 2 if dev_id.startswith("device:vst:") else 3
        connection.execute("INSERT INTO plugin_modules (module_id, path, arch, scanstate) VALUES (?,?,?,1)",
                           (number, f"X:\\Plugins\\{name}.{'dll' if arch == 2 else 'vst3'}", arch))
        connection.execute("INSERT INTO plugins (module_id, dev_identifier, name, vendor, version, subcategories, "
                           "enabled) VALUES (?,?,?,?,?,?,1)", (number, dev_id, name, vendor, "1.0", sub))
    connection.commit()
    connection.close()
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    prefs = tmp_path / "Roaming" / "Ableton"
    cfg = prefs / "Live 12.2.2" / "Preferences" / "Library.cfg"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(LIBRARY_CFG)
    db_dir = tmp_path / "Local" / "Ableton" / "Live Database"
    files_db = make_files_db(db_dir / "Live-files-12201.db")
    plugins_db = make_plugins_db(db_dir / "Live-plugins-1.db")
    backups = tmp_path / "Local" / "ableton-mcp-jj" / "backups"
    xmp_dir = make_sidecars(tmp_path / "User Library" / "Ableton Folder Info" / "12")
    monkeypatch.setattr(lib, "preferences_root", lambda: prefs)
    monkeypatch.setattr(lib, "database_dir", lambda: db_dir)
    monkeypatch.setattr(bw, "backup_root", lambda: backups)
    monkeypatch.setattr(bw, "running_live_processes", lambda: [])
    monkeypatch.setattr(bw, "sidecar_dir", lambda library_cfg=None: xmp_dir)
    return {"cfg": cfg, "files_db": files_db, "plugins_db": plugins_db, "db_dir": db_dir,
            "backups": backups, "prefs": prefs, "tmp": tmp_path, "xmp_dir": xmp_dir}


def sidecar(env, device_id):
    return env["xmp_dir"] / xmp_name(device_id)


def sidecar_files(env):
    return {path.name: path.read_bytes() for path in env["xmp_dir"].iterdir()}


def snapshot(*folders):
    """Every file's bytes and mtime, except SQLite's transient -wal/-shm (a read-only
    reader of a WAL database may create them; the database file itself must not change)."""
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for folder in folders if Path(folder).exists()
            for p in Path(folder).rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm"))}


def colors(files_db):
    connection = lib.connect_readonly(files_db)
    try:
        return dict(connection.execute("SELECT file_id, colors FROM files"))
    finally:
        connection.close()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def collection(plan, index):
    return next(entry for entry in plan["collections"] if entry["index"] == index)


def changes_by_id(plan):
    return {change["file_id"]: (change["colors_before"], change["colors_after"]) for change in plan["db_changes"]}


EDIT_SPEC = {
    "collections": {
        "Guitarra": {"add": ["Archetype*"], "remove": ["TONEX"], "rename": "Guitarra & Amps"},
        "4": {"visible": True},
        "FX": ["Kontakt 7"],
    }
}


# --- planning ----------------------------------------------------------------------

def test_plan_top_by_use_and_clear_ghosts_is_pure(env):
    before = snapshot(env["tmp"])
    plan = bw.plan_organization({"collections": {"Uso frequente": {"set": [{"top_by_use": 3}]}},
                                 "clear_ghosts": True})
    assert snapshot(env["tmp"]) == before
    assert plan["ok"] and not plan["errors"]
    entry = collection(plan, 1)
    # Moved Comp: 2 loads on its row + 40 on the stale duplicate left by the move.
    assert entry["add"] == ["Moved Comp (VST3)"]
    assert entry["remove"] == ["Solid EQ (VST3)"]
    assert entry["keep"] == ["AmpliTube 5 (VST3)", "EZdrummer 3 (VST3)"]
    assert entry["ghosts_cleared"] == ["Old Synth (VST3, ghost: not_installed)"]
    assert entry["other_items_kept"] == ["Kick.wav (sample)"]
    assert entry["counts"]["before"] == {"items": 5, "plugins": 3, "ghosts": 1, "other": 1}
    assert entry["counts"]["after"] == {"items": 4, "plugins": 3, "ghosts": 0, "other": 1}
    assert [(r["name"], r["score"], r["use_count_of_moved_rows"]) for r in plan["top_by_use"]] == [
        ("AmpliTube 5", 300, 0), ("EZdrummer 3", 119, 0), ("Moved Comp", 42, 40)]
    assert {g["name"] for g in plan["ghosts_cleared"]} == {"Old Synth", "Removed Amp", "Moved Comp"}
    assert changes_by_id(plan) == {
        107: (c(1, 6), c(6)), 111: (c(), c(1)), 112: (c(6), 1), 114: (c(1, 5), 1),
        115: (c(2) | 1 << 8, 1 | 1 << 8),  # unknown high bits are kept
    }
    assert plan["cfg_changes"] == []
    assert [t["after"] for t in plan["totals"]] == [4, 3, 3, 0, 1, 1, 1]
    assert "Applies only with Live closed; dry_run is the default." in plan["simulation"]
    assert '"Uso frequente" (red): 5 -> 4 items' in plan["simulation"]


def test_plan_add_remove_set_rename_visible(env):
    plan = bw.plan_organization(EDIT_SPEC)
    assert plan["ok"], plan["errors"]
    guitar = collection(plan, 2)
    assert guitar["add"] == ["Archetype Gojira (VST3)", "Archetype Plini (VST2)"]
    assert guitar["remove"] == ["TONEX (VST3)"]
    assert guitar["keep"] == ["AmpliTube 5 (VST3)", "Archetype Nolly (VST3)"]
    assert guitar["ghosts_kept"] == ["Removed Amp (VST2, ghost: not_installed)"]
    assert guitar["rename"] == {"before": "Guitarra", "after": "Guitarra & Amps"}
    assert collection(plan, 4)["visible"] == {"before": "false", "after": "true"}
    fx = collection(plan, 7)
    assert (fx["add"], fx["remove"], fx["keep"]) == (["Kontakt 7 (VST3)"], ["Twin Verb (VST3)"], [])
    assert plan["cfg_changes"] == [
        {"index": 2, "attribute": "DisplayName", "before": "Guitarra", "after": "Guitarra & Amps"},
        {"index": 4, "attribute": "IsEnabled", "before": "false", "after": "true"},
    ]
    assert changes_by_id(plan) == {101: (c(2), c()), 102: (c(), c(2)), 104: (c(), c(2)),
                                   108: (c(), c(7)), 109: (c(7), c())}
    changed = {change["file_id"]: change for change in plan["db_changes"]}
    assert changed[102]["collections_after"] == ["Guitarra & Amps"]


def test_set_with_list_shorthand_and_index_key(env):
    plan = bw.plan_organization({"collections": {"5": ["Pigments", "Kontakt 7"]}})
    synths = collection(plan, 5)
    assert synths["add"] == ["Kontakt 7 (VST3)"] and synths["keep"] == ["Pigments (VST3)"]
    assert synths["ghosts_kept"] == ["Old Synth (VST3, ghost: not_installed)"]


def test_nothing_to_change_is_an_empty_plan(env):
    plan = bw.plan_organization({"collections": {"Synths": {"add": ["Pigments"], "visible": True}}})
    assert plan["ok"] and plan["db_changes"] == [] and plan["cfg_changes"] == []
    assert "Nothing to change." in plan["simulation"]


# --- names, wildcards, ambiguity, ghosts -----------------------------------------------

def test_wildcards_are_simple_and_accent_insensitive(env):
    plan = bw.plan_organization({"collections": {"FX": {"add": ["archetype ?ojira", "ÁRCHETYPE N*"]}}})
    assert collection(plan, 7)["add"] == ["Archetype Gojira (VST3)", "Archetype Nolly (VST3)"]
    plan = bw.plan_organization({"collections": {"FX": {"add": ["Zzz*", "[x]*"]}}})
    assert plan["ok"] and plan["db_changes"] == []
    assert any("'Zzz*' matched no installed plugin" in w for w in plan["warnings"])


def test_vst2_and_vst3_prefers_vst3_with_warning(env):
    plan = bw.plan_organization({"collections": {"Synths": {"add": ["EZdrummer 3"]}}})
    assert plan["ok"] and collection(plan, 5)["add"] == ["EZdrummer 3 (VST3)"]
    assert any("installed as VST2 and VST3; using the VST3" in w for w in plan["warnings"])
    for item in ("EZdrummer 3 (VST2)", {"name": "ezdrummer 3", "format": "vst2"}):
        plan = bw.plan_organization({"collections": {"Synths": {"add": [item]}}})
        assert plan["ok"] and collection(plan, 5)["add"] == ["EZdrummer 3 (VST2)"]


def test_same_format_duplicates_are_refused_unless_disambiguated(env):
    plan = bw.plan_organization({"collections": {"Mix & Master": {"add": ["Twin Verb"]}}})
    assert not plan["ok"] and plan["db_changes"] == []
    assert "'Twin Verb' is ambiguous" in plan["errors"][0] and "file_id 110" in plan["errors"][0]
    with pytest.raises(bw.BrowserWriteError, match="plan has errors"):
        bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    plan = bw.plan_organization({"collections": {"Mix & Master": {"add": [{"file_id": 110}]}}})
    assert plan["ok"] and changes_by_id(plan) == {110: (c(), c(6))}


def test_remove_takes_every_format_of_the_name(env):
    plan = bw.plan_organization({"collections": {"3": {"remove": ["EZdrummer 3"]}}})
    assert plan["ok"] and plan["warnings"] == []
    assert collection(plan, 3)["remove"] == ["EZdrummer 3 (VST2)", "EZdrummer 3 (VST3)"]


def test_unknown_names_and_ghosts_are_errors(env):
    plan = bw.plan_organization({"collections": {
        "Synths": {"add": ["Old Synth", "Amplitube 6", {"file_id": 114}, {"file_id": 99999}]},
        "Guitarra": {"remove": ["Removed Amp"]},
        "Nope": {"add": ["TONEX"]},
        "9": {"visible": False}}})
    text = " | ".join(plan["errors"])
    assert not plan["ok"]
    assert "'Old Synth' is not an installed plugin (only a ghost row" in text
    assert "did you mean: AmpliTube 5?" in text
    assert "file_id 114 is a ghost row" in text and "file_id 99999 is not a plugin row" in text
    assert "ghosts are cleared with clear_ghosts" in text
    assert "no collection named 'Nope'" in text and "index 9 is out of range" in text


def test_top_by_use_never_picks_ghosts_and_warns_when_short(env):
    plan = bw.plan_organization({"collections": {"Teclas": {"set": [{"top_by_use": 50}]}}})
    names = [r["name"] for r in plan["top_by_use"]]
    assert "Old Synth" not in names and len(names) == 11
    assert any("only 11 installed plugins have been used" in w for w in plan["warnings"])


def test_spec_validation(env):
    bad_specs = [
        ({"collection": {}}, "unknown spec keys"),
        ({"collections": {"FX": {"ad": ["TONEX"]}}}, "unknown keys ad"),
        ({"collections": {"FX": {"add": "TONEX"}}}, "add must be a list"),
        ({"collections": {"FX": {"add": [3]}}}, "unsupported item"),
        ({"collections": {"FX": {"add": [{"top_by_use": 0}]}}}, "between 1 and"),
        ({"collections": {"FX": {"add": [{"name": "TONEX", "format": "AU"}]}}}, "VST2' or 'VST3"),
        ({"collections": {"FX": {}}}, "nothing to do"),
        ({"collections": {"FX": {"rename": "  "}}}, "non-empty"),
        ({"collections": {"FX": {"visible": "yes"}}}, "true or false"),
        ({"clear_ghosts": "yes"}, "true or false"),
        ("not json", "not valid JSON"),
        ([], "must be an object"),
    ]
    for spec, message in bad_specs:
        with pytest.raises(ValueError, match=message):
            bw.plan_organization(spec)
    plan = bw.plan_organization(json.dumps({"collections": {"FX": {"add": ["TONEX"], "remove": ["TONEX"]},
                                                            "Synths": {"rename": "fx"}}}))
    assert any("both added and removed: TONEX (VST3)" in e for e in plan["errors"])
    assert any("would share the name" in e for e in plan["errors"])


# --- apply -------------------------------------------------------------------------

def test_apply_dry_run_writes_nothing(env):
    plan = bw.plan_organization(EDIT_SPEC)
    before = snapshot(env["tmp"])
    result = bw.apply_organization(plan, live_check=lambda: LIVE_OPEN)
    assert result["dry_run"] and not result["applied"] and result["live_running"] == LIVE_OPEN
    assert snapshot(env["tmp"]) == before and not env["backups"].exists()


def test_apply_refuses_while_live_or_indexer_runs(env, monkeypatch):
    plan = bw.plan_organization(EDIT_SPEC)
    before = snapshot(env["tmp"])
    with pytest.raises(bw.LiveRunningError, match="Live must be closed"):
        bw.apply_organization(plan, dry_run=False, live_check=lambda: LIVE_OPEN)
    monkeypatch.setattr(bw, "running_live_processes", lambda: ["Ableton Index.exe"])
    with pytest.raises(bw.LiveRunningError, match="Ableton Index.exe"):
        bw.apply_organization(plan, dry_run=False)
    assert snapshot(env["tmp"]) == before and not env["backups"].exists()


def test_apply_writes_both_files_and_preserves_everything_else(env):
    original_cfg = env["cfg"].read_bytes()
    original_colors = colors(env["files_db"])
    plan = bw.plan_organization(EDIT_SPEC)
    result = bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert result["applied"] and result["verified"]
    assert (result["rows_updated"], result["library_cfg_edits"]) == (5, 2)

    expected_cfg = original_cfg.replace(
        b'Uri="color:colors=2" DisplayName="Guitarra"', b'Uri="color:colors=2" DisplayName="Guitarra &amp; Amps"'
    ).replace(b'DisplayName="Teclas" IconName="" Settings="" IsEnabled="false"',
              b'DisplayName="Teclas" IconName="" Settings="" IsEnabled="true"')
    assert expected_cfg != original_cfg
    assert env["cfg"].read_bytes() == expected_cfg  # CRLF, tabs, UTF-8 and other bytes untouched
    labels = lib.read_labels(env["cfg"])["collections"]
    assert labels[2]["name"] == "Guitarra & Amps" and labels[4]["visible"] is True

    now = colors(env["files_db"])
    expected = dict(original_colors)
    expected.update({101: c(), 102: c(2), 104: c(2), 108: c(7), 109: c()})
    assert now == expected
    connection = sqlite3.connect(env["files_db"])
    try:
        assert connection.execute("PRAGMA quick_check(files)").fetchone()[0] == "ok"
        assert connection.execute("SELECT * FROM search_aggregation_content").fetchall() == [(1, "amplitube", "amp")]
        assert "tokenize=AbletonTokenizer" in connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'search_aggregation'").fetchone()[0]
    finally:
        connection.close()

    backup = Path(result["backup_dir"])
    assert backup.parent == env["backups"] and backup.name.startswith("organizar-")
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    entries = {entry["name"]: entry for entry in manifest["files"]}
    assert entries["Library.cfg"]["sha256"] == hashlib.sha256(original_cfg).hexdigest()
    assert (backup / "Library.cfg").read_bytes() == original_cfg
    assert entries["Live-files-12201.db"]["sha256"] == sha(backup / "Live-files-12201.db")
    wal_entry = entries["Live-files-12201.db-wal"]
    assert wal_entry["original"] == str(env["db_dir"] / "Live-files-12201.db-wal")
    assert wal_entry.get("absent") or wal_entry["sha256"] == sha(backup / "Live-files-12201.db-wal")
    assert not list(env["cfg"].parent.glob("*.mcp-tmp"))
    # TONEX and one Twin Verb left their only collection: their sidecars went to the backup.
    gone = {xmp_name(TONEX), xmp_name("device:vst3:audiofx:a010")}
    assert gone <= set(entries) and not gone & set(sidecar_files(env))
    assert {row["name"]: row["sidecar"] for row in result["rows"]} == {
        "TONEX": "delete", "Archetype Gojira": "none", "Archetype Plini": "none", "Kontakt 7": "none",
        "Twin Verb": "delete"}
    # The same changes, addressed by index now that "Guitarra" was renamed, are a no-op.
    same = {"collections": {"2": EDIT_SPEC["collections"]["Guitarra"], "4": {"visible": True}, "FX": ["Kontakt 7"]}}
    again = bw.apply_organization(bw.plan_organization(same), dry_run=False, live_check=lambda: [])
    assert again["applied"] is False and again["note"] == "Nothing to change."
    with pytest.raises(bw.BrowserWriteError, match="no collection named 'Guitarra'"):
        bw.apply_organization(bw.plan_organization(EDIT_SPEC), dry_run=False, live_check=lambda: [])


def test_verification_reports_differences(env):
    plan = bw.plan_organization(EDIT_SPEC)
    problems = bw._verify_applied(plan, env["cfg"], env["files_db"])
    # nothing was written: 5 rows, 2 Library.cfg attributes and 2 sidecars to delete differ
    assert len(problems) == 9
    assert any("collection 2 DisplayName is 'Guitarra'" in p for p in problems)
    assert f"TONEX (VST3): {xmp_name(TONEX)} still exists" in problems


def test_clear_ghosts_keeps_the_rows(env):
    plan = bw.plan_organization({"clear_ghosts": True})
    bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    now = colors(env["files_db"])
    assert len(now) == len(FILE_ROWS)
    assert (now[112], now[114], now[115], now[116]) == (1, 1, 1 | 1 << 8, 1)
    assert now[100] == c(1, 2) and now[200] == c(1, 3)


def test_apply_refuses_a_stale_plan(env):
    plan = bw.plan_organization(EDIT_SPEC)
    connection = sqlite3.connect(env["files_db"])
    connection.execute("UPDATE files SET colors = ? WHERE file_id = 101", (c(2, 4),))
    connection.commit()
    connection.close()
    cfg_before, colors_before = env["cfg"].read_bytes(), colors(env["files_db"])
    with pytest.raises(bw.BrowserWriteError, match="changed since this plan was made"):
        bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert env["cfg"].read_bytes() == cfg_before and colors(env["files_db"]) == colors_before
    assert not env["backups"].exists()


def test_guarded_update_rolls_back_the_whole_transaction(env):
    plan = bw.plan_organization(EDIT_SPEC)
    changes = [dict(change) for change in plan["db_changes"]]
    changes[-1]["colors_before"] = 12345  # as if Live changed this row meanwhile
    before = colors(env["files_db"])
    with pytest.raises(bw.BrowserWriteError, match="changed since planning"):
        bw._write_colors(env["files_db"], changes)
    assert colors(env["files_db"]) == before


def test_failed_write_restores_the_backup(env, monkeypatch):
    original_cfg, original_db = env["cfg"].read_bytes(), sha(env["files_db"])

    def broken(path, changes):
        raise OSError("disk full")

    monkeypatch.setattr(bw, "_write_cfg_changes", broken)
    plan = bw.plan_organization(EDIT_SPEC)
    with pytest.raises(bw.BrowserWriteError, match="restored automatically"):
        bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert env["cfg"].read_bytes() == original_cfg and sha(env["files_db"]) == original_db


def test_atomic_write_keeps_the_original_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "Library.cfg"
    target.write_bytes(b"old\r\n")

    def fail(src, dst):
        raise OSError("locked")

    monkeypatch.setattr(bw.os, "replace", fail)
    with pytest.raises(OSError, match="locked"):
        bw.atomic_write_bytes(target, b"new\r\n")
    assert target.read_bytes() == b"old\r\n" and list(tmp_path.iterdir()) == [target]
    monkeypatch.undo()
    bw.atomic_write_bytes(target, b"new\r\n")
    assert target.read_bytes() == b"new\r\n" and list(tmp_path.iterdir()) == [target]


# --- .xmp sidecars --------------------------------------------------------------------------

# Remove, move between collections, add to a plugin with a sidecar and add to one without.
MOVE_SPEC = {"collections": {
    "Guitarra": {"remove": ["AmpliTube 5", "TONEX"]},
    "Mix & Master": {"add": ["TONEX", "Kontakt 7"]},
    "FX": {"add": ["Solid EQ"]},
}}


def test_plan_shows_each_changed_rows_sidecar(env):
    before = snapshot(env["tmp"])
    plan = bw.plan_organization(MOVE_SPEC)
    assert snapshot(env["tmp"]) == before
    assert plan["ok"], plan["errors"]
    rows = {change["name"]: change for change in plan["db_changes"]}
    assert {name: (row["sidecar"], row["bag_before"], row["bag_after"]) for name, row in rows.items()} == {
        "AmpliTube 5": ("update", [1, 2], [1]),  # removal
        "TONEX": ("update", [2], [6]),  # moved from Guitarra to Mix & Master
        "Solid EQ": ("update", [1, 6], [1, 6, 7]),  # addition
        "Kontakt 7": ("none", [], [6]),  # addition without a sidecar
    }
    assert rows["TONEX"]["sidecar_file"] == str(sidecar(env, TONEX)) and rows["Kontakt 7"]["sidecar_file"] is None
    assert any(w.startswith("Kontakt 7 (VST3): no .xmp sidecar") and "(sidecar: none)" in w
               and "Live kept a collection added this way" in w for w in plan["warnings"])
    assert plan["sources"]["xmp_dir"] == str(env["xmp_dir"])
    assert f"xmp TONEX (VST3): {xmp_name(TONEX)} [2] -> [6]" in plan["simulation"]
    assert "xmp Kontakt 7 (VST3): no .xmp db only (sidecar: none), collections [6]" in plan["simulation"]
    assert "Writes: 3 .xmp updated and 0 deleted (first), 4 row(s) in the Live-files db" in plan["simulation"]


def test_plan_reports_how_the_sidecars_match_the_db(env):
    report = bw.plan_organization({})["sidecars"]
    assert (report["folder"], report["exists"], report["files"]) == (str(env["xmp_dir"]), True, len(SIDECARS))
    assert report["installed_in_sync"] == 8 and report["out_of_sync"] == [] and report["db_only"] == []
    assert [(g["name"], g["xmp"], g["db"]) for g in report["ghost_sidecars"]] == [
        ("Unused Ghost (VST3, ghost: not_installed)", [4], []),
        ("Old Synth (VST3, ghost: not_installed)", [1, 5], [1, 5]),
        ("Removed Amp (VST2, ghost: not_installed)", [2], [2]),
    ]
    assert report["orphans"] == 1 and report["duplicates"] == [] and report["unreadable"] == []

    sidecar(env, PIGMENTS).write_bytes(xmp_bytes(PIGMENTS, [4, 5]))
    connection = sqlite3.connect(env["files_db"])
    connection.execute("UPDATE files SET colors = ? WHERE file_id = 108", (c(3),))  # Kontakt 7, db only
    connection.commit()
    connection.close()
    plan = bw.plan_organization({"collections": {"FX": {"add": ["Pigments"]}}})
    assert plan["ok"]
    assert plan["sidecars"]["out_of_sync"] == [
        {"name": "Pigments (VST3)", "file": xmp_name(PIGMENTS), "xmp": [4, 5], "db": [5]}]
    assert plan["sidecars"]["db_only"] == [{"name": "Kontakt 7 (VST3)", "db": [3]}]
    # The sidecar is rewritten to match the db after the change, with a warning.
    assert any(f"{xmp_name(PIGMENTS)} lists collections [4, 5] but the db has [5]; both will be [5, 7]" in w
               for w in plan["warnings"])
    assert plan["db_changes"][0]["bag_before"] == [4, 5] and plan["db_changes"][0]["bag_after"] == [5, 7]


def test_apply_writes_sidecars_before_the_db_and_keeps_every_other_byte(env, monkeypatch):
    original = sidecar_files(env)
    order = []
    real_sidecars, real_colors = bw._write_sidecars, bw._write_colors

    def write_sidecars(entries):
        order.append("xmp")
        real_sidecars(entries)

    def write_colors(path, changes):
        assert sidecar(env, TONEX).read_bytes() == xmp_bytes(TONEX, [6])  # already on disk
        order.append("db")
        real_colors(path, changes)

    monkeypatch.setattr(bw, "_write_sidecars", write_sidecars)
    monkeypatch.setattr(bw, "_write_colors", write_colors)
    result = bw.apply_organization(bw.plan_organization(MOVE_SPEC), dry_run=False, live_check=lambda: [])
    assert order == ["xmp", "db"]
    assert result["applied"] and result["verified"], result["note"]
    assert (result["rows_updated"], result["sidecars_updated"], result["sidecars_deleted"]) == (4, 3, 0)

    # Only the <rdf:li> lines changed: CreatorTool "Updated by ...", MetadataDate, LF, spaces kept.
    assert sidecar(env, AMP).read_bytes() == xmp_bytes(AMP, [1], updated=True)
    assert sidecar(env, AMP).read_bytes() == original[xmp_name(AMP)].replace(
        b"               <rdf:li>2</rdf:li>\n", b"")
    assert sidecar(env, SOLID).read_bytes() == xmp_bytes(SOLID, [1, 6, 7], updated=True)
    assert sidecar(env, TONEX).read_bytes() == xmp_bytes(TONEX, [6])
    now = sidecar_files(env)
    assert set(now) == set(original)  # nothing created (Kontakt 7 has none), no .mcp-tmp left
    changed = {xmp_name(AMP), xmp_name(TONEX), xmp_name(SOLID)}
    assert all(now[name] == data for name, data in original.items() if name not in changed)

    assert colors(env["files_db"])[108] == c(6)  # Kontakt 7, db only
    rows = {row["name"]: row for row in result["rows"]}
    assert (rows["Kontakt 7"]["sidecar"], rows["Kontakt 7"]["sidecar_file"]) == ("none", None)
    assert rows["AmpliTube 5"]["sidecar_file"] == str(sidecar(env, AMP))

    backup = Path(result["backup_dir"])
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    entries = {entry["name"]: entry for entry in manifest["files"]}
    assert {"Live-files-12201.db"} | changed <= set(entries)
    for name in changed:
        assert (backup / name).read_bytes() == original[name]
        assert entries[name]["sha256"] == hashlib.sha256(original[name]).hexdigest()
        assert entries[name]["original"] == str(env["xmp_dir"] / name)
    assert manifest["sidecar_dir"] == str(env["xmp_dir"])
    assert manifest["sidecars_not_written"] == [{"device_id": KONTAKT, "names": ["Kontakt 7 (VST3)"]}]

    restored = bw.restore_backup(backup, live_check=lambda: [])
    assert restored["restored"] and sidecar_files(env) == original and colors(env["files_db"])[108] == c()


def test_empty_bag_deletes_the_sidecar_and_restore_recreates_it(env):
    original = sidecar(env, TONEX).read_bytes()
    plan = bw.plan_organization({"collections": {"Guitarra": {"remove": ["TONEX"]}}})
    (change,) = plan["db_changes"]
    assert (change["sidecar"], change["bag_before"], change["bag_after"]) == ("delete", [2], [])
    assert "[2] -> deleted (empty bag, as Live does)" in plan["simulation"]
    result = bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert result["verified"] and result["sidecars_deleted"] == 1
    assert not sidecar(env, TONEX).exists() and colors(env["files_db"])[101] == c()
    backup = Path(result["backup_dir"])
    assert (backup / xmp_name(TONEX)).read_bytes() == original

    preview = bw.restore_backup(backup, dry_run=True, live_check=lambda: LIVE_OPEN)
    assert {Path(a["file"]).name: a["action"] for a in preview["files"]}[xmp_name(TONEX)] == "recreate"
    with pytest.raises(bw.LiveRunningError):
        bw.restore_backup(backup, live_check=lambda: LIVE_OPEN)
    assert not sidecar(env, TONEX).exists()
    restored = bw.restore_backup(backup, live_check=lambda: [])
    assert sidecar(env, TONEX).read_bytes() == original and colors(env["files_db"])[101] == c(2)
    # The restore can be undone too: its safety backup records the sidecar as absent.
    safety = json.loads((Path(restored["safety_backup"]) / "manifest.json").read_text(encoding="utf-8"))
    assert {e["name"]: e.get("absent") for e in safety["files"]}[xmp_name(TONEX)] is True
    bw.restore_backup(restored["safety_backup"], live_check=lambda: [], safety_backup=False)
    assert not sidecar(env, TONEX).exists()


def test_addition_without_a_sidecar_changes_the_db_only(env):
    original = sidecar_files(env)
    plan = bw.plan_organization({"collections": {"FX": {"add": ["Kontakt 7"]}}})
    assert plan["ok"] and plan["db_changes"][0]["sidecar"] == "none"
    result = bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert result["applied"] and result["verified"]
    assert [(r["name"], r["sidecar"], r["sidecar_file"], r["bag_after"]) for r in result["rows"]] == [
        ("Kontakt 7", "none", None, [7])]
    assert any("no .xmp sidecar" in w for w in result["warnings"])
    assert sidecar_files(env) == original and colors(env["files_db"])[108] == c(7)
    manifest = json.loads((Path(result["backup_dir"]) / "manifest.json").read_text(encoding="utf-8"))
    assert not [e for e in manifest["files"] if e["name"].endswith(".xmp")]
    # If Live writes a sidecar for it later, a restore warns that Live will re-apply it.
    (env["xmp_dir"] / "11111111-2222-5333-8444-555555555555.xmp").write_bytes(xmp_bytes(KONTAKT, [7]))
    preview = bw.restore_backup(result["backup_dir"], dry_run=True)
    assert any(w.startswith("Kontakt 7 (VST3): was changed in the db only") for w in preview["warnings"])


def test_two_sidecars_for_one_plugin_are_refused(env):
    (env["xmp_dir"] / "11111111-2222-5333-8444-555555555555.xmp").write_bytes(sidecar(env, TONEX).read_bytes())
    before = snapshot(env["tmp"])
    plan = bw.plan_organization({"collections": {"Guitarra": {"remove": ["TONEX"]}}})
    assert not plan["ok"]
    assert "TONEX (VST3): 2 .xmp files have deviceId device:vst3:audiofx:a002" in plan["errors"][0]
    assert plan["db_changes"][0]["sidecar"] == "error"
    with pytest.raises(bw.BrowserWriteError, match="2 .xmp files have deviceId"):
        bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert snapshot(env["tmp"]) == before and not env["backups"].exists()
    # A duplicate of a plugin that is not being changed is only reported.
    other = bw.plan_organization({"collections": {"FX": {"add": ["Pigments"]}}})
    assert other["ok"] and other["sidecars"]["duplicates"] == [{"device_id": TONEX, "files": sorted(
        ["11111111-2222-5333-8444-555555555555.xmp", xmp_name(TONEX)])}]


def test_clear_ghosts_also_removes_their_sidecars(env):
    original = sidecar_files(env)
    plan = bw.plan_organization({"clear_ghosts": True})
    assert plan["ok"], plan["errors"]
    actions = {tuple(e["names"]): (e["action"], e["bag_before"], e["db_row_changed"]) for e in plan["sidecar_changes"]}
    assert actions == {
        ("Old Synth (VST3, ghost: not_installed)",): ("delete", [1, 5], True),
        ("Removed Amp (VST2, ghost: not_installed)",): ("delete", [2], True),
        # db row already clear (an earlier db-only write): only the sidecar is left to remove
        ("Unused Ghost (VST3, ghost: not_installed)",): ("delete", [4], False),
        # stale duplicate of an installed plugin: the id's sidecar follows the installed row
        ("Moved Comp (VST3)",): ("none", [], True),
    }
    assert "[db row already clear]" in plan["simulation"]
    result = bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    assert result["verified"] and result["sidecars_deleted"] == 3
    assert [s["names"] for s in result["sidecars_only"]] == [["Unused Ghost (VST3, ghost: not_installed)"]]
    gone = {xmp_name(OLD_SYNTH), xmp_name(REMOVED_AMP), xmp_name(UNUSED_GHOST)}
    assert sidecar_files(env) == {name: data for name, data in original.items() if name not in gone}
    assert bw.apply_organization(bw.plan_organization({"clear_ghosts": True}), dry_run=False,
                                 live_check=lambda: [])["note"] == "Nothing to change."
    bw.restore_backup(result["backup_dir"], live_check=lambda: [])
    assert sidecar_files(env) == original


def test_installed_rows_sharing_one_sidecar_must_stay_together(env):
    # A renamed product scanned under both names (OB-Xa V / OP-Xa V on the real machine):
    # two installed rows, one deviceId, one sidecar that matches only one of them.
    connection = sqlite3.connect(env["files_db"])
    connection.execute("INSERT INTO files (file_id, parent_id, file_type, name, colors, use_count, flags, "
                       "device_type, device_arch, device_id) VALUES (117, 10, ?, 'Pigments Old', 1, 0, 3, 1, 16, ?)",
                       (PLUG, PIGMENTS))
    connection.commit()
    connection.close()
    connection = sqlite3.connect(env["plugins_db"])
    connection.execute("INSERT INTO plugin_modules (module_id, path, arch, scanstate) "
                       "VALUES (99, 'X:\\Old.vst3', 3, 1)")
    connection.execute("INSERT INTO plugins (module_id, dev_identifier, name, vendor, version, subcategories, enabled) "
                       "VALUES (99, ?, 'Pigments Old', 'Arturia', '1.0', 'Instrument', 1)", (PIGMENTS,))
    connection.commit()
    connection.close()
    report = bw.plan_organization({})["sidecars"]
    assert report["out_of_sync"] == [{"name": "Pigments Old (VST3)", "file": xmp_name(PIGMENTS), "xmp": [5],
                                      "db": [], "shared_with": ["Pigments (VST3)"]}]
    plan = bw.plan_organization({"collections": {"FX": {"add": ["Pigments"]}}})
    assert not plan["ok"]
    assert "Pigments (VST3), Pigments Old (VST3) share deviceId device:vst3:instr:a013" in plan["errors"][0]
    plan = bw.plan_organization({"collections": {"Synths": {"remove": ["Pigments"]}}})  # both end with none
    assert plan["ok"] and [e["action"] for e in plan["sidecar_changes"]] == ["delete"]


def test_sidecar_changed_after_planning_is_refused(env):
    plan = bw.plan_organization(MOVE_SPEC)
    amp = sidecar(env, AMP)
    amp.write_bytes(amp.read_bytes().replace(b"20:25:18", b"20:25:19"))  # e.g. Live touched it
    before = snapshot(env["tmp"])
    with pytest.raises(bw.BrowserWriteError, match="changed since this plan was made"):
        bw.apply_organization(plan, dry_run=False, live_check=lambda: [])
    # The write itself is guarded by the planned hash too, before anything is written.
    stale = [dict(entry, sha256_before="0" * 64) for entry in plan["sidecar_changes"] if entry["action"] == "update"]
    with pytest.raises(bw.BrowserWriteError, match="changed since planning"):
        bw._write_sidecars(stale)
    assert snapshot(env["tmp"]) == before and not env["backups"].exists()


def test_failed_db_write_puts_the_sidecars_back(env, monkeypatch):
    original, original_db = sidecar_files(env), sha(env["files_db"])

    seen = []

    def broken(path, changes):
        seen.append(sidecar(env, TONEX).exists())  # the sidecars were written first
        raise OSError("database is locked")

    monkeypatch.setattr(bw, "_write_colors", broken)
    with pytest.raises(bw.BrowserWriteError, match="restored automatically"):
        bw.apply_organization(bw.plan_organization({"collections": {"Guitarra": {"remove": ["AmpliTube 5", "TONEX"]}}}),
                              dry_run=False, live_check=lambda: [])
    assert seen == [False]
    assert sidecar_files(env) == original and sha(env["files_db"]) == original_db


def test_sidecar_that_cannot_be_edited_is_refused(env):
    amp = sidecar(env, AMP)
    amp.write_bytes(amp.read_bytes().replace(b"<rdf:li>1</rdf:li>\n               <rdf:li>2</rdf:li>",
                                             b"<rdf:li>1</rdf:li><rdf:li>2</rdf:li>"))
    spec = {"collections": {"Guitarra": {"remove": ["AmpliTube 5"]}}}
    plan = bw.plan_organization(spec)
    assert not plan["ok"] and "not laid out as Live writes it; refusing to edit it" in plan["errors"][0]
    amp.write_bytes(xmp_bytes(AMP, [1, 9]))
    plan = bw.plan_organization(spec)
    assert not plan["ok"] and "unexpected collection values ['1', '9']" in plan["errors"][0]
    amp.write_bytes(xmp_bytes(AMP, [1, 2]))
    (env["xmp_dir"] / "broken.xmp").write_bytes(b"<x:xmpmeta")
    plan = bw.plan_organization(spec)
    assert not plan["ok"] and "cannot be read (broken.xmp: not valid UTF-8 XML" in plan["errors"][0]
    assert bw.plan_organization({})["ok"]  # nothing to write: only reported
    assert bw.plan_organization({})["sidecars"]["unreadable"][0].startswith("broken.xmp")


def test_sidecar_parsing_and_rendering():
    device_id = "device:vst:audiofx:1?n=Rock&Roll"
    data = xmp_bytes(device_id, [3])
    assert b"n=Rock&amp;Roll" in data
    parsed = bw.parse_sidecar(data, "a.xmp")
    assert (parsed.device_id, parsed.bag, parsed.problem) == (device_id, [3], None)
    assert bw.render_sidecar(parsed, [7, 1, 3]) == xmp_bytes(device_id, [1, 3, 7])
    with pytest.raises(bw.BrowserWriteError):
        bw.render_sidecar(parsed, [])  # an empty bag is a deletion, never an empty file
    crlf = bw.parse_sidecar(data.replace(b"\n", b"\r\n"), "b.xmp")
    assert bw.render_sidecar(crlf, [2]) == xmp_bytes(device_id, [2]).replace(b"\n", b"\r\n")


def test_sidecar_dir_follows_the_user_library_of_library_cfg(tmp_path, monkeypatch):
    library = tmp_path / "Music" / "User Library"
    library.mkdir(parents=True)
    cfg = tmp_path / "Roaming" / "Ableton" / "Live 12.2.2" / "Preferences" / "Library.cfg"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(LIBRARY_CFG.replace(b'\t\t\t\t<ProjectName Value="User Library" />',
                                        f'\t\t\t\t<ProjectPath Value="{library.parent}" />\r\n'
                                        f'\t\t\t\t<ProjectName Value="User Library" />'.encode()))
    assert REAL_SIDECAR_DIR(cfg) == library / "Ableton Folder Info" / "12"
    cfg.write_bytes(LIBRARY_CFG)  # no location in Library.cfg: the installer's discovery decides
    default = tmp_path / "Documents" / "Ableton" / "User Library"
    monkeypatch.setattr(bw, "discover_user_library_remote_script_dirs", lambda: [default / "Remote Scripts"])
    assert REAL_SIDECAR_DIR(cfg) == default / "Ableton Folder Info" / "12"
    monkeypatch.setattr(bw, "discover_user_library_remote_script_dirs", lambda: [])
    with pytest.raises(lib.LibraryDataError, match="No Ableton User Library"):
        REAL_SIDECAR_DIR(cfg)


def test_missing_sidecar_folder_is_refused(env, monkeypatch):
    monkeypatch.setattr(bw, "sidecar_dir", lambda library_cfg=None: env["tmp"] / "Elsewhere" / "12")
    plan = bw.plan_organization({"collections": {"FX": {"add": ["Kontakt 7"]}}})
    assert not plan["ok"] and "does not exist although installed plugins are in collections" in plan["errors"][0]

    def nowhere(library_cfg=None):
        raise lib.LibraryDataError("No Ableton User Library found")

    monkeypatch.setattr(bw, "sidecar_dir", nowhere)
    plan = bw.plan_organization({"collections": {"FX": {"add": ["Kontakt 7"]}}})
    assert not plan["ok"] and "sidecar folder was not found" in plan["errors"][0]
    assert bw.plan_organization({})["ok"]


# --- backup and restore ---------------------------------------------------------------

def test_restore_round_trip_resets_the_journal(env):
    original_cfg, original_db = env["cfg"].read_bytes(), sha(env["files_db"])
    result = bw.apply_organization(bw.plan_organization(EDIT_SPEC), dry_run=False, live_check=lambda: [])
    backup = result["backup_dir"]
    wal, shm = env["db_dir"] / "Live-files-12201.db-wal", env["db_dir"] / "Live-files-12201.db-shm"
    wal.write_bytes(b"stale journal")
    shm.write_bytes(b"stale index")

    preview = bw.restore_backup(backup, dry_run=True, live_check=lambda: LIVE_OPEN)
    assert preview["dry_run"] and preview["live_running"] == LIVE_OPEN
    actions = {Path(a["file"]).name: a["action"] for a in preview["files"]}
    assert actions["Library.cfg"] == actions["Live-files-12201.db"] == "restore"
    assert actions["Live-files-12201.db-wal"] in ("delete", "restore")
    assert wal.exists() and env["cfg"].read_bytes() != original_cfg

    with pytest.raises(bw.LiveRunningError):
        bw.restore_backup(backup, live_check=lambda: LIVE_OPEN)
    restored = bw.restore_backup(backup, live_check=lambda: [])
    assert restored["restored"]
    assert env["cfg"].read_bytes() == original_cfg and sha(env["files_db"]) == original_db
    assert not shm.exists() and (not wal.exists() or wal.read_bytes() != b"stale journal")
    assert colors(env["files_db"])[101] == c(2)
    safety = Path(restored["safety_backup"])
    assert safety.parent == env["backups"] and (safety / "manifest.json").is_file()
    assert json.loads((safety / "manifest.json").read_text(encoding="utf-8"))["operation"].startswith("before restoring")


def test_restore_refuses_bad_backups(env):
    result = bw.apply_organization(bw.plan_organization(EDIT_SPEC), dry_run=False, live_check=lambda: [])
    backup = Path(result["backup_dir"])
    current = snapshot(env["prefs"], env["db_dir"])

    outside = env["tmp"] / "elsewhere"
    outside.mkdir()
    (outside / "manifest.json").write_text((backup / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(bw.BrowserWriteError, match="only backups made by this tool"):
        bw.restore_backup(outside, live_check=lambda: [])

    corrupt = env["backups"] / "organizar-corrupt"
    corrupt.mkdir()
    for item in backup.iterdir():
        (corrupt / item.name).write_bytes(item.read_bytes())
    (corrupt / "Library.cfg").write_bytes(b"<tampered />")
    with pytest.raises(bw.BrowserWriteError, match="does not match its manifest hash"):
        bw.restore_backup(corrupt, live_check=lambda: [])

    victim = env["tmp"] / "victim.txt"
    victim.write_text("keep me")
    for name, original in (("victim.txt", victim), ("Library.cfg", env["tmp"] / "Library.cfg"),
                           (xmp_name(TONEX), env["tmp"] / xmp_name(TONEX))):
        rogue = env["backups"] / f"organizar-rogue-{name}"
        rogue.mkdir()
        (rogue / name).write_text("payload")
        manifest = {"format": 1, "files": [{"name": name, "original": str(original),
                                            "sha256": sha(rogue / name), "size": 7}]}
        (rogue / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(bw.BrowserWriteError, match="outside Live's browser files"):
            bw.restore_backup(rogue, live_check=lambda: [])
    assert victim.read_text() == "keep me"
    assert snapshot(env["prefs"], env["db_dir"]) == current


def test_backup_names_do_not_collide(env, tmp_path):
    source = tmp_path / "Library.cfg"
    source.write_bytes(b"x")
    import datetime
    moment = datetime.datetime(2026, 11, 30, 12, 0, 0)
    first = bw.create_backup([source], "test", now=moment)
    second = bw.create_backup([source], "test", now=moment)
    assert (first.name, second.name) == ("organizar-20261130-120000", "organizar-20261130-120000-2")


# --- Library.cfg parsing -----------------------------------------------------------------

def test_parser_handles_quotes_and_gt_inside_values():
    line = label_line(5, "view:abc", "A &quot;b&quot; &lt;c&gt;", settings='{"k":"x>y \' z"}'.replace("'", "&apos;"))
    cfg = bw.parse_library_cfg(library_cfg_bytes([line]))
    assert cfg.labels[0].get("DisplayName") == 'A "b" <c>'
    assert cfg.labels[0].get("Settings") == '{"k":"x>y \' z"}'


@pytest.mark.parametrize("data, message", [
    (LIBRARY_CFG.replace(b'encoding="UTF-8"', b'encoding="ISO-8859-1"'), "not supported"),
    (LIBRARY_CFG.replace(b"\t\t</LabelInfos>", b"\t\t\t<!-- note -->\r\n\t\t</LabelInfos>"), "unexpected content"),
    (LIBRARY_CFG.replace(b'GroupRule="DEFAULT" />\r\n\t\t</LabelInfos>',
                         b'GroupRule="DEFAULT"></LabelInfo>\r\n\t\t</LabelInfos>'), "self-closing"),
    (LIBRARY_CFG.replace(b"</LabelInfos>", b"</LabelInfoz>"), "not valid XML"),
    (LIBRARY_CFG + b"<LabelInfos></LabelInfos>", "not valid XML"),
])
def test_parser_refuses_unknown_layouts(data, message):
    with pytest.raises(lib.LibraryDataError, match=message):
        bw.parse_library_cfg(data)


# --- saved-search labels -------------------------------------------------------------------

def test_label_format_copies_the_arturia_label():
    assert bw._compact_json(bw.label_settings("Arturia")) == ARTURIA_SETTINGS
    assert bw._compact_json(bw.LABEL_GROUP_RULE) == ARTURIA_GROUP_RULE


def test_create_label_dry_run_then_apply(env):
    before = snapshot(env["tmp"])
    preview = bw.create_label("Neural", "Neural DSP", live_check=lambda: LIVE_OPEN)
    assert snapshot(env["tmp"]) == before
    assert preview["dry_run"] and preview["inserted_after"] == "Arturia"
    assert preview["creator_matches"] == {"checked": True, "installed_plugins": 3, "examples": [
        "Archetype Gojira", "Archetype Nolly", "Archetype Plini"]}

    result = bw.create_label("Neural", {"creator": "Neural DSP"}, dry_run=False, live_check=lambda: [])
    assert result["applied"]
    uri = result["uri"]
    assert re.fullmatch(r"view:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", uri)
    settings = ARTURIA_SETTINGS.replace("Creator|Arturia", "Creator|Neural DSP")
    new_line = label_line(111, uri, "Neural", settings=settings, group_rule=ARTURIA_GROUP_RULE).encode() + b"\r\n"
    anchor = ARTURIA_LINE.encode() + b"\r\n"
    assert env["cfg"].read_bytes() == LIBRARY_CFG.replace(anchor, anchor + new_line)
    saved = lib.read_labels(env["cfg"])["saved_searches"]
    assert [s["name"] for s in saved] == ["Arturia", "Neural"]
    assert saved[1]["filter"] == json.loads(settings) and saved[1]["visible"] is True
    manifest = json.loads((Path(result["backup_dir"]) / "manifest.json").read_text(encoding="utf-8"))
    assert [f["name"] for f in manifest["files"]] == ["Library.cfg"]
    assert manifest["files"][0]["sha256"] == hashlib.sha256(LIBRARY_CFG).hexdigest()

    removed = bw.remove_label("neural", dry_run=False, live_check=lambda: [])
    assert removed["applied"] and removed["uri"] == uri
    assert env["cfg"].read_bytes() == LIBRARY_CFG


def test_create_label_escapes_and_filters(env):
    result = bw.create_label('Rock "N" Roll', {"creator": "Rock & Roll's", "kind": ["plugin"], "arch": ["VST3"]},
                             dry_run=False, live_check=lambda: [])
    saved = lib.read_labels(env["cfg"])["saved_searches"][-1]
    assert saved["name"] == 'Rock "N" Roll'
    assert saved["filter"]["filter"] == [{"kind": ["plugin"], "arch": ["vst3"], "keywords": ["Creator|Rock & Roll's"]}]
    assert "&amp;" in result["line"] and "&apos;" in result["line"] and "&quot;N&quot;" in result["line"]
    assert any("no installed plugin has vendor" in w for w in result["warnings"])


def test_create_label_refusals(env):
    before = snapshot(env["tmp"])
    for name in ("arturia", "SYNTHS"):
        with pytest.raises(bw.BrowserWriteError, match="already exists"):
            bw.create_label(name, "Arturia", live_check=lambda: [])
    for filter, message in (({"creator": "A|B"}, "must not contain"), ({"creator": "X", "kind": ["sample"]}, "unknown"),
                            ({"vendor": "X"}, "unknown keys"), (3, "filter must be")):
        with pytest.raises(ValueError, match=message):
            bw.create_label("New", filter)
    with pytest.raises(bw.LiveRunningError):
        bw.create_label("New", "Arturia", dry_run=False, live_check=lambda: LIVE_OPEN)
    assert snapshot(env["tmp"]) == before
    warn = bw.create_label("New", "neural dsp")["warnings"]
    assert any("'Neural DSP'" in w for w in warn)


def test_create_label_without_saved_searches_goes_before_builtin_views(env):
    env["cfg"].write_bytes(library_cfg_bytes(COLLECTION_LINES + BUILTIN_LINES))
    result = bw.create_label("Toontrack", "Toontrack", dry_run=False, live_check=lambda: [])
    assert result["inserted_after"] == "before the built-in views"
    uris = [label.uri for label in bw.read_library_cfg(env["cfg"]).labels]
    assert uris.index(result["uri"]) == uris.index("view:X-Drums") - 1


def test_remove_label_refusals(env):
    with pytest.raises(bw.BrowserWriteError, match="not a saved search"):
        bw.remove_label("Synths")
    with pytest.raises(bw.BrowserWriteError, match="saved searches: 'Arturia'"):
        bw.remove_label("Nothing")
    env["cfg"].write_bytes(library_cfg_bytes(COLLECTION_LINES + [ARTURIA_LINE, ARTURIA_LINE.replace(
        "Id=\"108\" Uri=\"view:1111", "Id=\"120\" Uri=\"view:9999")] + BUILTIN_LINES))
    with pytest.raises(bw.BrowserWriteError, match="refusing to guess"):
        bw.remove_label("Arturia")


# --- Live process check ----------------------------------------------------------------------

def fake_run(stdout="", returncode=0, error=None):
    def run(*args, **kwargs):
        if error:
            raise error
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")
    return run


TASKLIST = ('"System Idle Process","0","Services","0","8 K"\n'
            '"AbletonAudioCpl.exe","20320","Console","1","16.880 K"\n'
            '"mcp-server-ableton-live.exe","25704","Console","1","5.248 K"\n')


@pytest.mark.parametrize("stdout, returncode, error, expected", [
    (TASKLIST, 0, None, []),
    (TASKLIST + '"Ableton Live 12 Suite.exe","22260","Console","1","1.296.224 K"\n'
                '"Ableton Index.exe","15832","Console","1","85.116 K"\n', 0, None,
     ["Ableton Index.exe", "Ableton Live 12 Suite.exe"]),
    (TASKLIST + '"Ableton Live 12 Standard.exe","1","Console","1","1 K"\n', 0, None, ["Ableton Live 12 Standard.exe"]),
    ("", 0, None, ["unknown: tasklist returned no process list"]),
    ("INFO: No tasks are running which match the specified criteria.\n", 0, None,
     ["unknown: tasklist returned no process list"]),
    (TASKLIST, 1, None, ["unknown: tasklist returned no process list"]),
])
def test_tasklist_check_fails_closed(monkeypatch, stdout, returncode, error, expected):
    monkeypatch.setattr(bw.sys, "platform", "win32")
    monkeypatch.setattr(bw.subprocess, "run", fake_run(stdout, returncode, error))
    assert REAL_PROCESS_CHECK() == expected


def test_tasklist_failure_counts_as_running(monkeypatch):
    monkeypatch.setattr(bw.sys, "platform", "win32")
    monkeypatch.setattr(bw.subprocess, "run", fake_run(error=OSError("no tasklist")))
    assert REAL_PROCESS_CHECK()[0].startswith("unknown: tasklist failed")
    with pytest.raises(bw.LiveRunningError):
        bw.ensure_live_closed(REAL_PROCESS_CHECK)


# --- MCP tools -------------------------------------------------------------------------------

def call(mcp, tool, **arguments):
    result = asyncio.run(mcp.call_tool(tool, arguments))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


@pytest.fixture
def mcp():
    server = FastMCP("organize-test")
    tools_organize.register(server)
    return server


TOOL_NAMES = ("plan_plugin_organization", "organize_plugins", "create_browser_label", "restore_browser_backup")


def test_tools_are_registered_with_clear_descriptions(mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert set(TOOL_NAMES) <= set(tools)
    assert tools["plan_plugin_organization"].annotations.readOnlyHint is True
    for name in TOOL_NAMES[1:]:
        assert tools[name].annotations.destructiveHint is True
        assert "dry_run" in tools[name].inputSchema["properties"]
        assert tools[name].inputSchema["properties"]["dry_run"]["default"] is True
    for name in TOOL_NAMES:
        description = tools[name].description
        assert "only applies with live closed; dry_run is the default" in description.lower()
        assert "user_prompt" not in tools[name].inputSchema.get("properties", {})
    assert "top_by_use" in tools["organize_plugins"].description
    for name in ("plan_plugin_organization", "organize_plugins", "restore_browser_backup"):
        assert ".xmp" in tools[name].description


def test_tools_plan_and_dry_run_write_nothing(env, mcp):
    before = snapshot(env["tmp"])
    plan = call(mcp, "plan_plugin_organization", spec=EDIT_SPEC)
    assert plan["ok"] and len(plan["db_changes"]) == 5
    dry = call(mcp, "organize_plugins", spec=json.dumps(EDIT_SPEC))
    assert dry["dry_run"] and dry["plan"]["fingerprint"] == plan["fingerprint"]
    bad = call(mcp, "organize_plugins", spec={"collections": {"FX": {"add": ["Twin Verb"]}}})
    assert bad["plan"]["ok"] is False and "errors" in bad["note"]
    label = call(mcp, "create_browser_label", name="Neural", creator="Neural DSP")
    assert label["dry_run"] and label["creator_matches"]["installed_plugins"] == 3
    assert snapshot(env["tmp"]) == before
    with pytest.raises(ToolError, match="unknown spec keys"):
        call(mcp, "plan_plugin_organization", spec={"oops": 1})


def test_tools_apply_and_restore(env, mcp, monkeypatch):
    original_cfg, original_xmp = env["cfg"].read_bytes(), sidecar_files(env)
    monkeypatch.setattr(bw, "running_live_processes", lambda: LIVE_OPEN)
    with pytest.raises(ToolError, match="Live must be closed"):
        call(mcp, "organize_plugins", spec=EDIT_SPEC, dry_run=False)
    assert sidecar_files(env) == original_xmp
    monkeypatch.setattr(bw, "running_live_processes", lambda: [])
    applied = call(mcp, "organize_plugins", spec=EDIT_SPEC, dry_run=False)
    assert applied["applied"] and applied["verified"] and applied["sidecars_deleted"] == 2
    preview = call(mcp, "restore_browser_backup", path=applied["backup_dir"])
    assert preview["dry_run"] and env["cfg"].read_bytes() != original_cfg
    restored = call(mcp, "restore_browser_backup", path=applied["backup_dir"], dry_run=False)
    assert restored["restored"] and env["cfg"].read_bytes() == original_cfg
    assert sidecar_files(env) == original_xmp


def test_server_registers_organize_tools():
    import MCP_Server.server as server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert set(TOOL_NAMES) <= names
