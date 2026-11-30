"""Arturia preset search on a synthetic db.db3 and synthetic preset files."""
import asyncio
import json
import sqlite3

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from MCP_Server import arturia_presets as ap
from MCP_Server import tools_browser
from MCP_Server.live_library import LibraryDataError

SCHEMA = """
CREATE TABLE Instruments (key_id INTEGER PRIMARY KEY, name TEXT NOT NULL, display_name TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL, category_id INTEGER);
CREATE TABLE Types_V2 (key_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE Subtypes_V2 (key_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', type_key INTEGER NOT NULL);
CREATE TABLE Characteristics_Types (key_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE Characteristics (key_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, type_key INTEGER);
CREATE TABLE Preset_Id (key_id INTEGER PRIMARY KEY, name TEXT NOT NULL, type INTEGER NOT NULL DEFAULT 0,
  type_v2 INTEGER NOT NULL DEFAULT 0, subtype_v2 INTEGER NOT NULL DEFAULT 0, instrument_key INTEGER NOT NULL,
  sound_designer INTEGER NOT NULL DEFAULT 0, rating REAL NOT NULL DEFAULT 0.0, pack INTEGER NOT NULL DEFAULT 0,
  comment TEXT NOT NULL DEFAULT '', file_path TEXT UNIQUE NOT NULL);
CREATE TABLE Preset_Characteristics (key_id INTEGER PRIMARY KEY, preset_key INTEGER, characteristic_key INTEGER);
CREATE TABLE Featured (key_id INTEGER PRIMARY KEY, featured_idx INTEGER NOT NULL, instrument_key INTEGER NOT NULL,
  preset_key INTEGER NOT NULL);
"""
INSTRUMENTS = [(1, "Retro Piano V2", "2"), (2, "Retro Piano V3", "3"), (3, "Glow", "1"),
               (4, "Choir", "2"), (5, "Ghost Synth", "1")]
TYPES = [(1, "Piano"), (2, "Electric Piano"), (3, "Keys"), (4, "Sequence"), (5, "Pad"), (6, "Strings")]
SUBTYPES = [(1, "Grand", 1), (2, "Vintage EP", 2), (3, "Arpeggio", 4), (4, "Harp", 6), (5, "Warm Pad", 5)]
CHARS = [(1, "Bright"), (2, "Glassy"), (3, "Warm"), (4, "Dark"), (5, "Clean")]
# key, name, type, subtype, instrument, comment, characteristic keys, file exists
PRESETS = [
    (1, "Concert Grand", 1, 1, 2, "A bright concert piano for ballads", (1, 5), True),
    (2, "Dull Grand", 1, 1, 2, "", (4,), True),
    (3, "Tine Dream", 2, 2, 2, "electric", (1,), True),
    (4, "Old Grand", 1, 1, 1, "", (1,), True),
    (5, "Glow Arp", 4, 3, 3, "", (1,), True),
    (6, "Glow Harp", 6, 4, 3, "", (2,), True),
    (7, "Choir Bright Pad", 5, 5, 4, "", (1, 2), True),
    (8, "Missing File", 1, 1, 2, "", (1,), False),
    (9, "Ghost Preset", 1, 1, 5, "", (1,), True),
]
INSTALLED = ["Retro Piano V2", "Retro Piano V3", "Glow V", "Choir V2", "Folder Synth V"]


def field(text):
    return f"{len(text.encode('utf-8'))} {text}"


def preset_header(name, type_name, subtype, characteristics, comment):
    return " ".join([
        "22 serialization::archive 10 0 7 0 7", field(name), field("Factory"), "51 0", field(type_name),
        "0 0 7 0 2 4 Warm 1 0", field(comment), "1622819069 10 1.2.3.4 0 0 0 5 0 0 0",
        field("Characteristics"), field(characteristics), field("Subtype"), field(subtype),
        field("Type"), field(type_name), "0 0 0 887 0 0 0 14 ArpSeq_ArpMode 0",
    ])


@pytest.fixture
def arturia(tmp_path, monkeypatch):
    presets = tmp_path / "Arturia" / "Presets"
    rows = []
    for key, name, t, s, instrument, comment, _, exists in PRESETS:
        path = presets / f"Product {instrument}" / "Factory" / name
        if exists:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic")
        rows.append((key, name, t, s, instrument, comment, str(path)))
    db = presets / "db.db3"
    connection = sqlite3.connect(db)
    connection.executescript(SCHEMA)
    connection.executemany("INSERT INTO Instruments (key_id, name, version) VALUES (?,?,?)", INSTRUMENTS)
    connection.executemany("INSERT INTO Types_V2 VALUES (?,?)", TYPES)
    connection.executemany("INSERT INTO Subtypes_V2 VALUES (?,?,?)", SUBTYPES)
    connection.executemany("INSERT INTO Characteristics (key_id, name, type_key) VALUES (?,?,1)", CHARS)
    connection.executemany("INSERT INTO Preset_Id (key_id, name, type_v2, subtype_v2, instrument_key, comment, "
                           "file_path) VALUES (?,?,?,?,?,?,?)", rows)
    connection.executemany("INSERT INTO Preset_Characteristics (preset_key, characteristic_key) VALUES (?,?)",
                           [(p[0], c) for p in PRESETS for c in p[6]])
    connection.execute("INSERT INTO Featured VALUES (1, 0, 2, 1)")
    connection.commit()
    connection.close()

    folder = presets / "Folder Synth V" / "Factory" / "Bank"
    folder.mkdir(parents=True)
    (folder / "Warm Keys").write_text(preset_header(
        "Warm Keys", "Keys", "Soft Synth", "Characteristics,Warm|Soft;Genres,Pop;", "A warm synthetic keys."),
        encoding="latin-1")
    (folder / "Not A Preset").write_text("plain text")
    (presets / "Folder Synth V" / "presets.featured.xml").write_text("<x/>")
    tutorial = presets / "Folder Synth V" / "Tutorials"
    tutorial.mkdir()
    (tutorial / "Step1").write_text(preset_header("Step1", "Keys", "Tutorial", "", "Lesson."), encoding="latin-1")
    monkeypatch.setattr(ap, "arturia_presets_dir", lambda: presets)
    monkeypatch.setattr(ap, "installed_arturia_names", lambda plugins_db=None: list(INSTALLED))
    return presets


def names(result):
    return [(p["plugin"], p["name"]) for p in result["presets"]]


def test_mapping_and_legacy_rules():
    mapping = ap.map_instruments(INSTRUMENTS, INSTALLED)
    assert mapping == {1: "Retro Piano V2", 2: "Retro Piano V3", 3: "Glow V", 4: "Choir V2"}
    assert ap.map_instruments(INSTRUMENTS, None)[5] == "Ghost Synth"
    assert ap.legacy_products(["Mini V3", "Mini V4", "OB-Xa V", "OP-Xa V", "Pigments", "Jup-8 V4", "Jup-8000 V"]) == {"Mini V3", "OB-Xa V"}
    assert ap.legacy_products(["OB-Xa V", "Prophet V3"]) == set()


def test_exact_type_and_characteristic_alias(arturia):
    result = ap.search_presets(preset_type="piano", character="cristalino")
    assert names(result) == [("Retro Piano V3", "Concert Grand")]
    preset = result["presets"][0]
    assert (preset["score"], preset["matched"], preset["featured"]) == (2.5, ["Bright", "Clean"], True)
    assert result["query"]["type_match"] == "exact"
    assert result["skipped_older_generations"] == ["Retro Piano V2"]
    assert result["installed_filter"] is True


def test_partial_type_matches_subtypes(arturia):
    result = ap.search_presets(preset_type="vintage")
    assert names(result) == [("Retro Piano V3", "Tine Dream")]
    assert result["query"]["type_match"] == "contains"


def test_default_search_skips_sequences_missing_files_and_uninstalled(arturia):
    result = ap.search_presets()
    found = {name for _, name in names(result)}
    assert found == {"Concert Grand", "Dull Grand", "Tine Dream", "Glow Harp", "Choir Bright Pad", "Warm Keys"}
    assert result["total_matches"] == 6


def test_text_scoring_and_ranking(arturia):
    result = ap.search_presets(text="concert BALLADS")
    assert result["presets"][0]["name"] == "Concert Grand" and result["presets"][0]["score"] == 2.5
    ranked = ap.search_presets(character="Bright,Glassy")
    # top-3 sums: Retro Piano V3 1.5+1, Choir V2 2, Glow V 1 (the arpeggio is left out)
    assert [p["plugin"] for p in ranked["plugins"]] == ["Retro Piano V3", "Choir V2", "Glow V"]


def test_presets_read_from_files(arturia):
    result = ap.search_presets(character="warm")
    assert result["presets"] == [{"plugin": "Folder Synth V", "name": "Warm Keys", "type": "Keys/Soft Synth",
                                  "score": 1, "matched": ["Warm"], "comment": "A warm synthetic keys."}]


def test_product_filter_and_legacy_opt_in(arturia):
    result = ap.search_presets(product="retro piano v2")
    assert names(result) == [("Retro Piano V2", "Old Grand")]
    assert "skipped_older_generations" not in result
    both = ap.search_presets(product="Retro Piano", limit=2)
    assert both["query"]["products"] == ["Retro Piano V2", "Retro Piano V3"]
    assert len(both["presets"]) == 2
    with pytest.raises(ValueError, match="Available: Choir V2"):
        ap.search_presets(product="Nope")


def test_limits_and_warnings(arturia):
    single = ap.search_presets(product="Retro Piano V3", limit=2)
    assert len(single["presets"]) == 2
    loose = ap.search_presets(character="Sparkly")
    assert loose["total_matches"] == 0 and "Arturia types:" in loose["hint"]
    assert any("Sparkly" in w for w in loose["warnings"])
    for bad in (0, 101, True):
        with pytest.raises(ValueError, match="limit"):
            ap.search_presets(limit=bad)


def test_without_installed_filter(arturia, monkeypatch):
    def fail(plugins_db=None):
        raise LibraryDataError("no scan")
    monkeypatch.setattr(ap, "installed_arturia_names", fail)
    result = ap.search_presets(product="Ghost Synth")
    assert names(result) == [("Ghost Synth", "Ghost Preset")]
    assert result["installed_filter"] is False and "no scan" in result["warnings"][0]


def test_missing_database_and_read_only(arturia, tmp_path):
    before = {p: p.read_bytes() for p in arturia.rglob("*") if p.is_file()}
    ap.search_presets(character="Bright")
    assert {p: p.read_bytes() for p in arturia.rglob("*") if p.is_file()} == before
    (arturia / "db.db3").unlink()
    with pytest.raises(LibraryDataError, match="db.db3"):
        ap.search_presets()


def test_tool_call(arturia):
    server = FastMCP("arturia-test")
    tools_browser.register(server)
    result = asyncio.run(server.call_tool("search_arturia_presets", {"type": "piano", "character": "cristalino"}))
    blocks = result[0] if isinstance(result, tuple) else result
    payload = json.loads(blocks[0].text)
    assert payload["presets"][0]["name"] == "Concert Grand"
    with pytest.raises(ToolError, match="limit must be"):
        asyncio.run(server.call_tool("search_arturia_presets", {"limit": 0}))
