"""Offline browser-library readers and their MCP tools, on synthetic fixtures only.

Every fixture (Library.cfg, Live-files db, Live-plugins db) is built in tmp_path with
the same layout Live 12.2 uses; no user data is read.
"""
import asyncio
import json
import os
import sqlite3
from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from MCP_Server import live_library as lib
from MCP_Server import tools_browser

PLUG = lib.PLUGIN_FILE_TYPE
FLDR = 0x666C6472  # 'fldr'
WAV = 0x7761762D  # 'wav-'

LIBRARY_CFG = """<?xml version="1.0" encoding="UTF-8"?>
<Ableton MajorVersion="5" MinorVersion="12.0_12203" Creator="Ableton Live 12.2.2">
  <ContentLibrary>
    <LabelInfos>
      <LabelInfo Id="1" Uri="color:colors=1" DisplayName="Daily" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="2" Uri="color:colors=2" DisplayName="Amps &amp; Pedals" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="3" Uri="color:colors=3" DisplayName="Rhythm" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="4" Uri="color:colors=4" DisplayName="" IconName="" Settings="" IsEnabled="false" GroupRule="DEFAULT" />
      <LabelInfo Id="5" Uri="color:colors=5" DisplayName="Synths" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="6" Uri="color:colors=6" DisplayName="Mix" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="8" Uri="query:Everything" DisplayName="" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="9" Uri="view:0000-acme" DisplayName="Acme" IconName="" Settings='{"filter":[{"kind":["plugin"],"keywords":["Creator|Acme"]}]}' IsEnabled="true" GroupRule='{"group":[{"keyword":"Creator"}]}' />
      <LabelInfo Id="10" Uri="view:X-Drums" DisplayName="" IconName="" Settings="" IsEnabled="true" GroupRule="DEFAULT" />
      <LabelInfo Id="11" Uri="view:X-Clips" DisplayName="" IconName="" Settings="" IsEnabled="false" GroupRule="DEFAULT" />
    </LabelInfos>
  </ContentLibrary>
</Ableton>
"""

FILES_SCHEMA = """
CREATE TABLE files (file_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, file_type INTEGER,
  subtype INTEGER DEFAULT 0, file_kind INTEGER DEFAULT 0, mod_date INTEGER, file_size INTEGER,
  aggr_id INTEGER, name TEXT, colors INTEGER DEFAULT 1, md_version INTEGER DEFAULT 0,
  scanner_version INTEGER DEFAULT 0, use_count INTEGER DEFAULT 0, place_id INTEGER NOT NULL DEFAULT 0,
  flags INTEGER DEFAULT 3, device_type INTEGER DEFAULT 0, device_arch INTEGER DEFAULT 0,
  device_id TEXT, edit_source TEXT, edit_date INTEGER, fe_version INTEGER DEFAULT 0);
CREATE TABLE version (version INT, platform INT);
CREATE TABLE search_aggregation (content TEXT);
"""

# (file_id, parent_id, file_type, name, colors, use_count, flags, device_type, device_arch, device_id)
FILE_ROWS = [
    (10, 0, FLDR, "Custom", 1, 0, 3, 0, 0, None),
    (11, 0, FLDR, "Acme", 1, 0, 3, 0, 0, None),
    (12, 0, FLDR, "Old Vendor", 1, 0, 3, 0, 0, None),
    (13, 10, FLDR, "Sub", 1, 0, 3, 0, 0, None),
    (14, 0, FLDR, "Samples", 1, 0, 3, 0, 0, None),
    (100, 11, PLUG, "Alpha Amp", 0b111, 50, 3, 2, 16, "device:vst3:audiofx:aaaa-0001"),
    (101, 11, PLUG, "Beta Synth", 1, 5, 3, 1, 16, "device:vst3:instr:bbbb-0002"),
    (102, 10, PLUG, "Beta Synth", 0b1001, 12, 19, 1, 8, "device:vst:instr:1111?n=Beta%20Synth"),
    (103, 13, PLUG, "Gamma Verb", 0b10000001, 3, 3, 2, 8, "device:vst:audiofx:2222?n=GammaVerb"),
    (104, 10, PLUG, "Gamma Verb", 0b11, 9, 19, 2, 8, "device:vst:audiofx:2222?n=GammaVerb"),
    (105, 12, PLUG, "Old Lab", 0b101, 80, 19, 1, 16, "device:vst3:instr:dddd-0004"),
    (106, 11, PLUG, "Twin A", 0b100001, 1, 3, 1, 16, "device:vst3:instr:eeee-0005"),
    (107, 11, PLUG, "Twin B", 1, 0, 3, 1, 16, "device:vst3:instr:eeee-0005"),
    (108, 10, PLUG, "$R0TMP", 1, 1, 19, 2, 8, "device:vst:audiofx:2222?n=$R0TMP"),
    (109, 11, PLUG, "Delta Delay", 1, 0, 3, 2, 16, "device:vst3:audiofx:ffff-0006"),
    (110, 11, PLUG, "Midi Tool", 1, 0, 3, 0, 16, "device:vst3:midifx:9999-0007"),
    (200, 14, WAV, "Kick 01.wav", 0b11, 2, 3, 0, 0, None),
    (201, 14, WAV, "Snare 01.wav", 1, 7, 3, 0, 0, None),
    (202, 14, WAV, "Zero.wav", 0, 0, 3, 0, 0, None),
]

PLUGINS_SCHEMA = """
CREATE TABLE plugin_modules (module_id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, arch INTEGER DEFAULT 0,
  processor INTEGER DEFAULT 0, scanstate INTEGER DEFAULT 0, fingerprint TEXT);
CREATE TABLE plugins (plugin_id INTEGER PRIMARY KEY AUTOINCREMENT, module_id INTEGER DEFAULT 0,
  dev_identifier TEXT, name TEXT, vendor TEXT, version TEXT, sdk_version TEXT, flags INTEGER DEFAULT 0,
  scanstate INTEGER DEFAULT 0, subcategories TEXT, enabled INTEGER DEFAULT 0);
CREATE TABLE plugin_domains (id TEXT, module_id INTEGER DEFAULT 0, relpath TEXT, enabled INTEGER DEFAULT 0);
CREATE TABLE version (version INT, platform INT);
"""

MODULE_ROWS = [
    (1, r"X:\VST3\Acme\Alpha.vst3", 3), (2, r"X:\VST3\Acme\Beta.vst3", 3),
    (3, r"X:\VST2\Sub\GammaVerb.dll", 2), (4, r"X:\VST3\Acme\Twin A.vst3", 3),
    (5, r"X:\VST3\Acme\Twin B.vst3", 3), (6, r"X:\VST3\Acme\Delta.vst3", 3),
    (7, r"X:\VST3\Acme\Midi Tool.vst3", 3), (8, r"X:\VST2\helper.dll", 2),
    (9, r"X:\VST2\Epsilon.dll", 2), (10, r"X:\VST3\Zeta\Epsilon.vst3", 3),
]

# (module_id, dev_identifier, name, vendor, version, subcategories, enabled)
PLUGIN_ROWS = [
    (1, "device:vst3:audiofx:aaaa-0001", "Alpha Amp", "Acme", "1.0", "Fx|Distortion", 1),
    (2, "device:vst3:instr:bbbb-0002", "Beta Synth", "Acme", "2.1", "Instrument|Synth", 1),
    (3, "device:vst:audiofx:2222?n=GammaVerb", "Gamma Verb", "", "100", "", 1),
    (4, "device:vst3:instr:eeee-0005", "Twin A", "Acme", "1.0", "Instrument", 1),
    (5, "device:vst3:instr:eeee-0005", "Twin B", "Acme", "2.0", "Instrument", 1),
    (6, "device:vst3:audiofx:ffff-0006", "Delta Delay", "\u00c1cm\u00e9 Labs", "1.0", "Fx|Delay", 0),
    (7, "device:vst3:midifx:9999-0007", "Midi Tool", "Acme", "1.0", "Fx", 1),
    (9, "device:vst:instr:3333?n=Epsilon", "Epsilon", "Zeta Audio", "1.0", "", 1),
    (10, "device:vst3:instr:cccc-0008", "Epsilon", "Zeta Audio", "1.0", "Instrument", 1),
]


def make_sqlite(path, schema, statements):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(schema)
    for sql, rows in statements:
        connection.executemany(sql, rows)
    connection.commit()
    connection.close()
    return path


def make_files_db(path, rows=FILE_ROWS):
    return make_sqlite(path, FILES_SCHEMA, [
        ("INSERT INTO files (file_id, parent_id, file_type, name, colors, use_count, flags, device_type, "
         "device_arch, device_id) VALUES (?,?,?,?,?,?,?,?,?,?)", rows),
        ("INSERT INTO version VALUES (?, ?)", [(12201, 1)]),
    ])


def make_plugins_db(path):
    return make_sqlite(path, PLUGINS_SCHEMA, [
        ("INSERT INTO plugin_modules (module_id, path, arch, scanstate) VALUES (?,?,?,1)", MODULE_ROWS),
        ("INSERT INTO plugins (module_id, dev_identifier, name, vendor, version, subcategories, enabled) "
         "VALUES (?,?,?,?,?,?,?)", PLUGIN_ROWS),
    ])


@pytest.fixture
def library(tmp_path, monkeypatch):
    prefs = tmp_path / "prefs"
    cfg = prefs / "Live 12.2.2" / "Preferences" / "Library.cfg"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(LIBRARY_CFG, encoding="utf-8")
    old = prefs / "Live 12.1.10" / "Preferences" / "Library.cfg"
    old.parent.mkdir(parents=True)
    old.write_text(LIBRARY_CFG.replace("Daily", "Old name"), encoding="utf-8")
    db_dir = tmp_path / "Live Database"
    files_db = make_files_db(db_dir / "Live-files-12201.db")
    plugins_db = make_plugins_db(db_dir / "Live-plugins-1.db")
    monkeypatch.setattr(lib, "preferences_root", lambda: prefs)
    monkeypatch.setattr(lib, "database_dir", lambda: db_dir)
    return {"prefs": prefs, "cfg": cfg, "db_dir": db_dir, "files_db": files_db, "plugins_db": plugins_db}


def snapshot(*folders):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for folder in folders
            for p in Path(folder).rglob("*") if p.is_file()}


# --- locating files -------------------------------------------------------------

def test_library_cfg_picks_newest_version_numerically(tmp_path):
    for version in ("12.1.5", "12.1.10", "12.0.2"):
        path = tmp_path / f"Live {version}" / "Preferences" / "Library.cfg"
        path.parent.mkdir(parents=True)
        path.write_text("<Ableton />")
    (tmp_path / "Live Reports").mkdir()
    assert lib.list_live_versions(tmp_path) == ["12.0.2", "12.1.5", "12.1.10"]
    assert lib.find_library_cfg(root=tmp_path).parts[-3] == "Live 12.1.10"
    assert lib.find_library_cfg("Live 12.1.5", root=tmp_path).parts[-3] == "Live 12.1.5"
    with pytest.raises(lib.LibraryDataError, match="12.1.10"):
        lib.find_library_cfg("11.3", root=tmp_path)


def test_library_cfg_macos_layout_and_missing_root(tmp_path):
    path = tmp_path / "Live 12.2.2" / "Library.cfg"
    path.parent.mkdir()
    path.write_text("<Ableton />")
    assert lib.find_library_cfg(root=tmp_path) == path
    with pytest.raises(lib.LibraryDataError, match="Library.cfg was not found"):
        lib.find_library_cfg(root=tmp_path / "nothing")


def test_files_db_highest_number_wins_over_mtime(tmp_path):
    new = make_files_db(tmp_path / "Live-files-12201.db")
    old = make_files_db(tmp_path / "Live-files-1218.db")
    os.utime(new, (1_000_000, 1_000_000))
    assert lib.find_files_db(folder=tmp_path) == new
    assert lib.find_files_db(1218, folder=tmp_path) == old
    with pytest.raises(lib.LibraryDataError, match="available: 1218, 12201"):
        lib.find_files_db("999", folder=tmp_path)
    with pytest.raises(lib.LibraryDataError, match="no Live-files"):
        lib.find_files_db(folder=tmp_path / "empty")


def test_plugins_db_highest_number(tmp_path):
    make_plugins_db(tmp_path / "Live-plugins-1.db")
    newest = make_plugins_db(tmp_path / "Live-plugins-2.db")
    assert lib.find_plugins_db(tmp_path) == newest
    with pytest.raises(lib.LibraryDataError, match="Live-plugins"):
        lib.find_plugins_db(tmp_path / "empty")


# --- Library.cfg ------------------------------------------------------------------

def test_read_labels(library):
    labels = lib.read_labels(library["cfg"])
    assert labels["collections"][2] == {"name": "Amps & Pedals", "visible": True}
    assert labels["collections"][4] == {"name": None, "visible": False}
    assert 7 not in labels["collections"]
    (saved,) = labels["saved_searches"]
    assert saved["name"] == "Acme" and saved["uri"] == "view:0000-acme"
    assert saved["filter"]["filter"][0]["keywords"] == ["Creator|Acme"]
    assert saved["group_rule"] == {"group": [{"keyword": "Creator"}]}
    assert {b["label"]: b["visible"] for b in labels["builtin"]} == {"Everything": True, "Drums": True, "Clips": False}


def test_read_labels_rejects_bad_xml(tmp_path):
    bad = tmp_path / "Library.cfg"
    bad.write_text("<Ableton><LabelInfos>")
    with pytest.raises(lib.LibraryDataError, match="not valid XML"):
        lib.read_labels(bad)


# --- correspondence / ghosts --------------------------------------------------------

def test_classification_rules(library):
    rows = {r["file_id"]: r for r in lib.read_browser_rows(library["files_db"]) if r["is_plugin"]}
    installed = lib.read_installed_plugins(library["plugins_db"])["plugins"]
    lib.classify_plugin_rows(list(rows.values()), installed)
    status = {fid: (r["status"], r.get("reason"), r.get("installed_as")) for fid, r in rows.items()}
    assert status[100] == ("installed", None, None)
    assert status[102] == ("ghost", "not_installed", "Beta Synth (VST3)")  # other format, own item
    assert status[103] == ("installed", None, None)
    assert status[104] == ("ghost", "stale_duplicate", "Gamma Verb (VST2)")  # moved plugin's old row
    assert status[105] == ("ghost", "not_installed", None)
    assert status[108] == ("ghost", "not_installed", "Gamma Verb (VST2)")  # same VST2 id, other dll
    assert status[109] == ("ghost", "disabled_in_scan", None)
    assert rows[106]["plugin"]["name"] == "Twin A" and rows[107]["plugin"]["name"] == "Twin B"
    assert (rows[110]["kind"], rows[110]["format"]) == ("midi_effect", "VST3")
    assert (rows[102]["kind"], rows[102]["format"]) == ("instrument", "VST2")


def test_unknown_status_without_scan(library):
    rows = [r for r in lib.read_browser_rows(library["files_db"]) if r["is_plugin"]]
    lib.classify_plugin_rows(rows, None)
    assert {r["status"] for r in rows} == {"unknown"}


# --- browser organization -----------------------------------------------------------

def test_browser_organization_report(library):
    report = lib.browser_organization()
    cols = {c["index"]: c for c in report["collections"]}
    assert [c["color"] for c in report["collections"]] == ["red", "orange", "yellow", "green", "blue", "purple", "gray"]
    assert (cols[1]["name"], cols[1]["bit_value"], cols[1]["item_count"], cols[1]["plugins"], cols[1]["ghosts"]) == ("Daily", 2, 3, 2, 1)
    assert [i["name"] for i in cols[1]["items"]] == ["Alpha Amp", "Kick 01.wav", "Gamma Verb"]
    assert cols[1]["items"][1] == {"name": "Kick 01.wav", "type": "sample", "folder": "Samples", "use_count": 2}
    assert cols[1]["items"][2]["ghost"] == "stale_duplicate"
    assert (cols[4]["name"], cols[4]["visible"], cols[4]["item_count"]) == (None, False, 0)
    assert (cols[7]["name"], cols[7]["visible"], [i["name"] for i in cols[7]["items"]]) == (None, None, ["Gamma Verb"])
    assert cols[3]["items"] == [{"name": "Beta Synth", "format": "VST2", "kind": "instrument", "folder": "Custom",
                                 "use_count": 12, "ghost": "not_installed", "installed_as": "Beta Synth (VST3)"}]
    assert report["saved_searches"][0]["name"] == "Acme"
    assert report["sidebar_builtin"] == {"visible": ["Everything", "Drums"], "hidden": ["Clips"]}
    assert report["plugins"] == {"browser_rows": 11, "installed": 8, "rows_in_collections": 6,
                                 "by_format": {"VST3": 7, "VST2": 4}}
    ghosts = report["ghosts"]
    assert (ghosts["count"], ghosts["in_collections"]) == (5, 3)
    assert ghosts["by_reason"] == {"not_installed": 3, "stale_duplicate": 1, "disabled_in_scan": 1}
    assert [g["name"] for g in ghosts["items"]] == ["Old Lab", "Beta Synth", "Gamma Verb", "$R0TMP", "Delta Delay"]
    assert ghosts["items"][0] == {"name": "Old Lab", "format": "VST3", "use_count": 80,
                                  "ghost": "not_installed", "collections": ["Amps & Pedals"]}
    assert [(t["name"], t["use_count"]) for t in report["top_used"]][:3] == [("Old Lab", 80), ("Alpha Amp", 50), ("Beta Synth", 12)]
    assert report["top_used"][1]["collections"] == ["Daily", "Amps & Pedals"]
    assert "warnings" not in report
    assert report["sources"]["files_db"].endswith("Live-files-12201.db")


def test_browser_organization_limits(library):
    report = lib.browser_organization(max_items=3)
    listed = sum(len(c["items"]) for c in report["collections"])
    omitted = sum(c.get("items_omitted", 0) for c in report["collections"])
    assert listed == 3 and listed + omitted == 8
    assert len(report["ghosts"]["items"]) == 3 and report["ghosts"]["items_omitted"] == 2
    compact = lib.browser_organization(include_items=False)
    assert all("items" not in c for c in compact["collections"])
    assert [g["name"] for g in compact["ghosts"]["items"]] == ["Old Lab", "Beta Synth", "Gamma Verb"]
    for bad in (0, 1001, True, 2.5):
        with pytest.raises(ValueError, match="max_items"):
            lib.browser_organization(max_items=bad)


def test_browser_organization_degrades_without_optional_files(library):
    library["plugins_db"].unlink()
    library["cfg"].unlink()
    (library["prefs"] / "Live 12.1.10" / "Preferences" / "Library.cfg").unlink()
    report = lib.browser_organization()
    assert report["ghosts"]["count"] is None
    assert all(c["name"] is None for c in report["collections"])
    assert len(report["warnings"]) == 2
    assert "Ghost detection unavailable" in report["warnings"][1]
    assert all("ghost" not in item for c in report["collections"] for item in c["items"])


def test_browser_organization_requires_files_db(library):
    library["files_db"].unlink()
    with pytest.raises(lib.LibraryDataError, match="Live-files"):
        lib.browser_organization()


def test_explicit_version_and_paths(library):
    report = lib.browser_organization(live_version="12.1.10")
    assert report["collections"][0]["name"] == "Old name"
    other = make_files_db(library["db_dir"] / "Live-files-1218.db", rows=FILE_ROWS[:5])
    assert lib.browser_organization(db_version=1218)["plugins"]["browser_rows"] == 0
    assert lib.browser_organization(files_db=other)["plugins"]["browser_rows"] == 0


def test_unsupported_schema_is_refused(tmp_path):
    db = make_sqlite(tmp_path / "Live-files-1.db", "CREATE TABLE files (file_id INTEGER, name TEXT);", [])
    with pytest.raises(lib.LibraryDataError, match="lacks columns .*colors"):
        lib.read_browser_rows(db)
    empty = make_sqlite(tmp_path / "Live-plugins-1.db", "CREATE TABLE other (x);", [])
    with pytest.raises(lib.LibraryDataError, match="table 'plugins' not found"):
        lib.read_installed_plugins(empty)


# --- inventory ----------------------------------------------------------------------

def test_installed_plugin_inventory(library):
    report = lib.installed_plugin_inventory()
    by_name = {(p["name"], p["format"]): p for p in report["plugins"]}
    assert (report["installed"], report["disabled"], report["matched"], report["truncated"]) == (8, 1, 9, False)
    assert report["by_kind"] == {"effect": 2, "instrument": 5, "midi_effect": 1}
    assert by_name[("Alpha Amp", "VST3")]["use_count"] == 50
    assert by_name[("Alpha Amp", "VST3")]["collections"] == ["Daily", "Amps & Pedals"]
    assert by_name[("Gamma Verb", "VST2")]["use_count"] == 3  # stale duplicate row not counted
    assert by_name[("Gamma Verb", "VST2")]["collections"] == ["Collection 7"]
    assert by_name[("Beta Synth", "VST3")]["collections"] == []  # the VST2 ghost keeps its own collection
    assert (by_name[("Twin A", "VST3")]["use_count"], by_name[("Twin B", "VST3")]["use_count"]) == (1, 0)
    assert by_name[("Delta Delay", "VST3")]["enabled"] is False
    assert "indexed" not in by_name[("Delta Delay", "VST3")]
    assert by_name[("Epsilon", "VST2")]["indexed"] is False
    assert by_name[("Alpha Amp", "VST3")]["path"] == r"X:\VST3\Acme\Alpha.vst3"
    assert report["same_name_in_vst2_and_vst3"] == ["Epsilon"]
    assert report["modules_without_plugin"] == {"count": 1, "paths": [r"X:\VST2\helper.dll"]}
    assert [p["vendor"] for p in report["plugins"]][0] == "Acme"
    assert report["plugins"][-1]["vendor"] == ""


def test_inventory_filters(library):
    names = lambda **kw: [(p["name"], p["format"]) for p in lib.installed_plugin_inventory(**kw)["plugins"]]  # noqa: E731
    assert names(filter="acme labs") == [("Delta Delay", "VST3")]  # accent-insensitive vendor
    assert names(filter="EPSILON zeta", arch="vst2") == [("Epsilon", "VST2")]
    assert {n for n, _ in names(arch="VST")} == {"Gamma Verb", "Epsilon"}
    assert {n for n, _ in names(kind="fx")} == {"Alpha Amp", "Gamma Verb", "Delta Delay"}
    assert names(kind="midi effect") == [("Midi Tool", "VST3")]
    limited = lib.installed_plugin_inventory(max_items=2)
    assert (limited["returned"], limited["truncated"]) == (2, True)
    with pytest.raises(ValueError, match="arch"):
        lib.installed_plugin_inventory(arch="clap")
    with pytest.raises(ValueError, match="kind"):
        lib.installed_plugin_inventory(kind="drums")


def test_inventory_requires_plugins_db_but_not_files_db(library):
    library["files_db"].unlink()
    report = lib.installed_plugin_inventory()
    assert report["plugins"][0]["use_count"] is None and report["plugins"][0]["collections"] is None
    assert any("Usage and collections unavailable" in w for w in report["warnings"])
    library["plugins_db"].unlink()
    with pytest.raises(lib.LibraryDataError, match="Live-plugins"):
        lib.installed_plugin_inventory()


# --- read-only guarantees -------------------------------------------------------------

def test_sources_are_never_written(library, monkeypatch):
    statements = []
    original = lib.connect_readonly

    def tracing(path):
        connection = original(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(lib, "connect_readonly", tracing)
    before = snapshot(library["prefs"], library["db_dir"])
    lib.browser_organization()
    lib.installed_plugin_inventory(filter="a")
    assert snapshot(library["prefs"], library["db_dir"]) == before
    assert statements and all(s.lstrip().upper().startswith(("SELECT", "PRAGMA")) for s in statements)
    assert not any("search_aggregation" in s for s in statements)


def test_connect_readonly_refuses_writes(library):
    connection = lib.connect_readonly(library["files_db"])
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE files SET colors = 1")
    finally:
        connection.close()
    with pytest.raises(lib.LibraryDataError, match="not found"):
        lib.connect_readonly(library["db_dir"] / "missing.db")


# --- MCP tools -------------------------------------------------------------------------

def call(mcp, name, **arguments):
    result = asyncio.run(mcp.call_tool(name, arguments))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


@pytest.fixture
def mcp():
    server = FastMCP("browser-test")
    tools_browser.register(server)
    return server


def test_tools_are_registered_read_only(mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name in ("get_browser_organization", "list_installed_plugins", "search_arturia_presets"):
        assert tools[name].annotations.readOnlyHint is True
        assert tools[name].annotations.destructiveHint is False
    params = tools["list_installed_plugins"].inputSchema["properties"]
    assert set(params) == {"filter", "arch", "kind", "max_items"}


def test_tools_return_compact_json(library, mcp):
    organization = call(mcp, "get_browser_organization", include_items=False)
    assert organization["ghosts"]["count"] == 5
    inventory = call(mcp, "list_installed_plugins", filter="twin")
    assert [p["name"] for p in inventory["plugins"]] == ["Twin A", "Twin B"]


def test_tools_report_clear_errors(library, mcp):
    library["files_db"].unlink()
    with pytest.raises(ToolError, match="Live-files"):
        call(mcp, "get_browser_organization")
    with pytest.raises(ToolError, match="arch must be one of"):
        call(mcp, "list_installed_plugins", arch="clap")


def test_server_registers_browser_tools():
    import MCP_Server.server as server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"get_browser_organization", "list_installed_plugins", "search_arturia_presets"} <= names
