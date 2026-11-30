"""VST3 Configure (Default.appc) generation and the isolated parameter worker.

No real plugin is ever loaded here. The worker is replaced by canned payloads built
from the spike's golden files (``spikes/appc/appc``: two files Live itself wrote and
one example), Live's plugin database is a synthetic SQLite file in tmp_path, and
every write goes under tmp_path.
"""
import asyncio
import copy
import ctypes
import datetime
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from MCP_Server import plugin_config as pc
from MCP_Server import tools_plugins
from MCP_Server import vst3_worker

REPO = Path(__file__).resolve().parent.parent
GOLDEN_DIR = REPO / "spikes" / "appc" / "appc"
ON_WINDOWS = sys.platform == "win32"

PLUGINS_SCHEMA = """
CREATE TABLE plugin_modules (module_id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, arch INTEGER DEFAULT 0,
  processor INTEGER DEFAULT 0, scanstate INTEGER DEFAULT 0, fingerprint TEXT);
CREATE TABLE plugins (plugin_id INTEGER PRIMARY KEY AUTOINCREMENT, module_id INTEGER DEFAULT 0,
  dev_identifier TEXT, name TEXT, vendor TEXT, version TEXT, sdk_version TEXT, flags INTEGER DEFAULT 0,
  scanstate INTEGER DEFAULT 0, subcategories TEXT, enabled INTEGER DEFAULT 0);
CREATE TABLE version (version INT, platform INT);
"""

AUG_UID = "41727475-4156-4953-4153-747250726f63"
PIANO_UID = "41727475-4156-4953-5069-613350726f63"
GOJIRA_UID = "abcdef01-9182-faeb-4e44-53504154474a"

# name, vendor, kind, uid, golden file, fingerprint
VST3_PLUGINS = [
    ("Augmented STRINGS", "Arturia", "instr", AUG_UID, "AugStrings_regen.appc", "19a46b0:6806fc92"),
    ("Piano V3", "Arturia", "instr", PIANO_UID, "PianoV3_regen.appc", "1854f60:6806e1b6"),
    ("Archetype Gojira", "Neural DSP", "audiofx", GOJIRA_UID, "ArchetypeGojira_exemplo.appc", "605ec00:60010530"),
]

# Flags as real plugins report them (seen in the spike and the validation run).
AUTOMATE, READ_ONLY, HIDDEN, PROGRAM, BYPASS = 1, 2, 16, 0x8000, 0x10001
EXTRA = {
    AUG_UID: [
        (9000, "Extra Knob", AUTOMATE), (100000, "MIDI CC helper 0|0 [0]", 0x400),
        (100100, "VST_ProgramChange_0", PROGRAM), (100200, "Level Meter", AUTOMATE | READ_ONLY),
        (100300, "Hidden Thing", AUTOMATE | HIDDEN), (100400, "Pitch Bend", 0),
        (100500, "MPE_Aftertouch_3", 0),
    ],
    PIANO_UID: [(47, "VST3_PitchBend", 0)],
    GOJIRA_UID: [(773352680, "Bypass", BYPASS), (1835232512, "MIDI CC 0|0", 0),
                 (1835232513, "MIDI CC 0|1", 0)],
}


def golden_bytes(filename):
    # The index stores LF; a Windows checkout with core.autocrlf turns it into CRLF.
    return (GOLDEN_DIR / filename).read_bytes().replace(b"\r\n", b"\n")


def golden_params(filename):
    doc = json.loads(golden_bytes(filename))
    return [(p["id"], p["name"]) for p in doc["groups"][0]["parameters"]]


def payload_for(name, vendor, uid, filename):
    params = [{"index": i, "id": pid, "title": title, "short_title": title[:8], "units": "dB" if i == 0 else "",
               "step_count": 0, "default": 0.5, "unit_id": 0, "flags": AUTOMATE}
              for i, (pid, title) in enumerate(golden_params(filename))]
    for pid, title, flags in EXTRA[uid]:
        params.append({"index": len(params), "id": pid, "title": title, "short_title": "", "units": "",
                       "step_count": 1, "default": 0.0, "unit_id": 0, "flags": flags})
    return {"ok": True, "worker_version": 1, "uid": uid, "path": "x",
            "factory": {"vendor": vendor, "url": ""},
            "class": {"uid": uid, "category": "Audio Module Class", "name": name},
            "classes": [], "separate_controller": False, "parameters": params}


class FakeRunner:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def __call__(self, path, *, cid=None, name=None, timeout=None):
        self.calls.append({"path": path, "cid": cid, "name": name, "timeout": timeout})
        return copy.deepcopy(self.payloads[cid])


def make_plugins_db(path, plugins_dir):
    import sqlite3
    path.parent.mkdir(parents=True, exist_ok=True)
    modules, plugins = [], []

    def add(name, vendor, dev, subcats, fingerprint, *, enabled=1, arch=3, ext=".vst3", folder=None):
        module_id = len(modules) + 1
        file = plugins_dir / (folder or vendor or "_") / (name + ext)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"MZ fake " + name.encode())
        modules.append((module_id, str(file), arch, fingerprint))
        plugins.append((module_id, dev, name, vendor, "1.0", subcats, enabled))

    for name, vendor, kind, uid, _, fingerprint in VST3_PLUGINS:
        add(name, vendor, f"device:vst3:{kind}:{uid}", "Instrument|Synth" if kind == "instr" else "Fx",
            fingerprint)
    add("Guitar Rig 5", "Native Instruments GmbH", "device:vst:audiofx:1315522357?n=Guitar%20Rig%205", "",
        "4c4a270:574dca0e", arch=2, ext=".dll")
    add("Twin", "Acme", "device:vst3:instr:aaaaaaaa-0000-0000-0000-000000000001", "Instrument", "1:1")
    add("Twin", "Acme", "device:vst3:instr:aaaaaaaa-0000-0000-0000-000000000002", "Instrument", "2:2",
        folder="Acme2")
    add("Sleeping", "Acme", "device:vst3:audiofx:bbbbbbbb-0000-0000-0000-000000000003", "Fx", "3:3", enabled=0)
    add("Odd Vendor Synth", "Odd/Vendor", "device:vst3:instr:cccccccc-0000-0000-0000-000000000004",
        "Instrument", "4:4", folder="Odd")
    add("No Print", "Acme", "device:vst3:audiofx:dddddddd-0000-0000-0000-000000000005", "Fx", "")
    connection = sqlite3.connect(path)
    connection.executescript(PLUGINS_SCHEMA)
    connection.executemany(
        "INSERT INTO plugin_modules (module_id, path, arch, scanstate, fingerprint) VALUES (?,?,?,1,?)", modules)
    connection.executemany(
        "INSERT INTO plugins (module_id, dev_identifier, name, vendor, version, subcategories, enabled) "
        "VALUES (?,?,?,?,?,?,?)", plugins)
    connection.commit()
    connection.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """LOCALAPPDATA (Live db + our cache) and the User Library all under tmp_path."""
    local = tmp_path / "local"
    db = local / "Ableton" / "Live Database" / "Live-plugins-1.db"
    make_plugins_db(db, tmp_path / "VST3")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    library = tmp_path / "User Library"
    (library / "Remote Scripts").mkdir(parents=True)
    monkeypatch.setattr(pc, "discover_user_library_remote_script_dirs", lambda: [library / "Remote Scripts"])
    payloads = {uid: payload_for(name, vendor, uid, filename)
                for name, vendor, _, uid, filename, _ in VST3_PLUGINS}
    runner = FakeRunner(payloads)
    monkeypatch.setattr(pc, "run_vst3_worker", runner)
    return {"tmp": tmp_path, "local": local, "db": db, "library": library, "runner": runner,
            "payloads": payloads, "target": tmp_path / "target"}


def appc_at(root, vendor, name):
    return Path(root) / "Defaults" / "Plug-In Configurations" / "VST3s" / vendor / name / "Default.appc"


# --- Default.appc generation: byte for byte like Live ------------------------------------

@pytest.mark.parametrize("name,vendor,kind,uid,filename,fingerprint", VST3_PLUGINS)
def test_generated_file_is_byte_identical_to_live(env, name, vendor, kind, uid, filename, fingerprint):
    ids = [pid for pid, _ in golden_params(filename)]
    result = pc.configure_plugin(name, ids, dry_run=False, target_root=env["target"])
    path = appc_at(env["target"], vendor, name)
    assert result["status"] == "created" and result["path"] == str(path)
    assert path.read_bytes() == golden_bytes(filename)
    assert result["parameter_count"] == len(ids) and result["backup"] is None
    assert [(p["x_slot"], p["y_slot"]) for p in result["parameters"][:6]] == [(0, 0), (0, 1), (0, 2), (0, 3),
                                                                             (1, 0), (1, 1)]


def test_build_appc_format_details(env):
    ref = pc.find_plugin("Augmented STRINGS")
    data = pc.build_appc(ref, [(1, "Morph"), (2, "Ünïcode")])
    assert not data.startswith(b"\xef\xbb\xbf") and b"\r" not in data and not data.endswith(b"\n")
    assert b'"device-id": "device:vst3:instr:' + AUG_UID.encode() + b'?n=Augmented%20STRINGS"' in data
    assert "Ünïcode".encode("utf-8") in data
    doc = json.loads(data)
    assert list(doc) == ["id", "version", "device-id", "mpe-enabled", "mpe-settings", "groups"]
    assert list(doc["groups"][0]["parameters"][0]) == ["name", "id", "x-slot", "y-slot"]


def test_device_name_encoding():
    ref = pc.PluginRef("A $B/C&D", "V", "1", "audiofx", "u-1", "device:vst3:audiofx:u-1", "p", "")
    assert pc.device_id(ref) == "device:vst3:audiofx:u-1?n=A%20$B%2FC%26D"


# --- dry run, diff, backup, atomic write ---------------------------------------------------

def test_dry_run_is_the_default_and_writes_nothing(env):
    result = pc.configure_plugin("Archetype Gojira", ["Input Gain", "Output Gain"], target_root=env["target"])
    assert result["dry_run"] is True and result["status"] == "would-create"
    assert [a["name"] for a in result["diff"]["added"]] == ["Input Gain", "Output Gain"]
    assert "dry_run=false" in result["next_step"]
    assert not env["target"].exists()
    assert "NEW instances" in result["note"]


def test_same_parameters_give_an_empty_diff(env):
    path = appc_at(env["target"], "Arturia", "Piano V3")
    path.parent.mkdir(parents=True)
    path.write_bytes(golden_bytes("PianoV3_regen.appc"))
    current = pc.get_plugin_configuration("Piano V3", target_root=env["target"])
    ids = [p["id"] for p in current["parameters"]]
    result = pc.configure_plugin("Piano V3", ids, dry_run=False, target_root=env["target"])
    assert result["status"] == "unchanged" and result["backup"] is None
    assert result["diff"] == {"added": [], "removed": [], "order_changed": False, "empty": True}
    assert list(path.parent.iterdir()) == [path]


def test_diff_reports_added_removed_and_order(env):
    (a, name_a), (b, name_b), (c, name_c), (d, name_d) = golden_params("ArchetypeGojira_exemplo.appc")[:4]
    pc.configure_plugin("Archetype Gojira", [a, b, c], dry_run=False, target_root=env["target"])
    result = pc.configure_plugin("Archetype Gojira", [c, a, d], target_root=env["target"])
    assert result["status"] == "would-update"
    assert result["diff"] == {"added": [{"id": d, "name": name_d}], "removed": [{"id": b, "name": name_b}],
                              "order_changed": True, "empty": False}
    same_order = pc.configure_plugin("Archetype Gojira", [a, c], target_root=env["target"])
    assert same_order["diff"]["order_changed"] is False and same_order["diff"]["empty"] is False


def test_update_keeps_backup_and_never_overwrites_one(env):
    path = appc_at(env["target"], "Arturia", "Augmented STRINGS")
    path.parent.mkdir(parents=True)
    original = golden_bytes("AugStrings_regen.appc")
    path.write_bytes(original)
    now = datetime.datetime(2026, 11, 30, 12, 0, 0)
    stamp = path.with_name("Default.appc.bak-20261130-120000")
    stamp.write_bytes(b"older backup")
    first = pc.configure_plugin("Augmented STRINGS", [1, 2], dry_run=False, target_root=env["target"], now=now)
    assert first["status"] == "updated"
    assert first["backup"] == str(stamp.with_name(stamp.name + "-1"))
    assert stamp.read_bytes() == b"older backup"
    assert Path(first["backup"]).read_bytes() == original
    second = pc.configure_plugin("Augmented STRINGS", [2, 1], dry_run=False, target_root=env["target"], now=now)
    assert second["backup"] == str(stamp.with_name(stamp.name + "-2"))
    assert Path(second["backup"]).read_bytes() == pc.build_appc(pc.find_plugin("Augmented STRINGS"),
                                                                [(1, "Morph"), (2, "Color")])
    assert sorted(p.name for p in path.parent.iterdir()) == [
        "Default.appc", "Default.appc.bak-20261130-120000", "Default.appc.bak-20261130-120000-1",
        "Default.appc.bak-20261130-120000-2"]


def test_dry_run_names_the_backup_it_would_make(env):
    path = appc_at(env["target"], "Arturia", "Augmented STRINGS")
    path.parent.mkdir(parents=True)
    path.write_bytes(golden_bytes("AugStrings_regen.appc"))
    result = pc.configure_plugin("Augmented STRINGS", [1], target_root=env["target"],
                                 now=datetime.datetime(2026, 1, 2, 3, 4, 5))
    assert result["status"] == "would-update"
    assert result["backup"].endswith("Default.appc.bak-20260102-030405")
    assert not Path(result["backup"]).exists()


def test_write_is_atomic(env, monkeypatch):
    path = appc_at(env["target"], "Arturia", "Augmented STRINGS")
    path.parent.mkdir(parents=True)
    original = golden_bytes("AugStrings_regen.appc")
    path.write_bytes(original)

    def broken_replace(src, dst):
        raise OSError("disk full")

    with monkeypatch.context() as patch:  # only os.replace; the env fixture stays in place
        patch.setattr(pc.os, "replace", broken_replace)
        with pytest.raises(OSError, match="disk full"):
            pc.configure_plugin("Augmented STRINGS", [9000], dry_run=False, target_root=env["target"])
    assert path.read_bytes() == original
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]
    result = pc.configure_plugin("Augmented STRINGS", [9000], dry_run=False, target_root=env["target"])
    assert json.loads(path.read_bytes())["groups"][0]["parameters"][0]["id"] == 9000
    assert Path(result["backup"]).read_bytes() == original
    leftovers = [p.name for p in path.parent.iterdir()
                 if p.name != "Default.appc" and not p.name.startswith("Default.appc.bak-")]
    assert leftovers == []


def test_mpe_settings_of_the_current_file_are_kept(env):
    path = appc_at(env["target"], "Arturia", "Piano V3")
    path.parent.mkdir(parents=True)
    doc = json.loads(golden_bytes("PianoV3_regen.appc"))
    doc["mpe-enabled"] = True
    doc["mpe-settings"]["last-note-channel"] = 8
    path.write_text(json.dumps(doc, indent=4), encoding="utf-8")
    pc.configure_plugin("Piano V3", [1, 2], dry_run=False, target_root=env["target"])
    written = json.loads(path.read_bytes())
    assert written["mpe-enabled"] is True and written["mpe-settings"]["last-note-channel"] == 8


# --- where the file goes ------------------------------------------------------------------

def test_target_root_keeps_the_user_library_untouched(env):
    pc.configure_plugin("Archetype Gojira", [1706566249], dry_run=False, target_root=env["target"])
    assert appc_at(env["target"], "Neural DSP", "Archetype Gojira").is_file()
    assert [p.name for p in env["library"].iterdir()] == ["Remote Scripts"]


def test_default_destination_is_the_user_library(env):
    result = pc.configure_plugin("Archetype Gojira", [1706566249], dry_run=False)
    assert result["path"] == str(appc_at(env["library"], "Neural DSP", "Archetype Gojira"))
    assert result["folder_rule"].startswith("inferred")
    again = pc.get_plugin_configuration("Archetype Gojira")
    assert again["exists"] and again["folder_rule"].startswith("verified")
    assert again["parameters"] == [{"slot": 0, "id": 1706566249, "name": "Input Gain", "x_slot": 0, "y_slot": 0}]


def test_no_user_library_is_a_clear_error(env, monkeypatch):
    monkeypatch.setattr(pc, "discover_user_library_remote_script_dirs", lambda: [])
    with pytest.raises(pc.PluginConfigError, match="No Ableton User Library"):
        pc.get_plugin_configuration("Piano V3")


def test_existing_file_in_another_folder_is_reused(env):
    other = appc_at(env["target"], "Neural DSP Technologies", "Archetype Gojira")
    other.parent.mkdir(parents=True)
    other.write_bytes(golden_bytes("ArchetypeGojira_exemplo.appc"))
    current = pc.get_plugin_configuration("Archetype Gojira", target_root=env["target"])
    assert current["path"] == str(other) and current["folder_rule"].startswith("found")
    assert current["parameter_count"] == 16 and current["device_id_matches"] is True


def test_unusable_vendor_folder_is_refused(env):
    with pytest.raises(pc.PluginConfigError, match="cannot be used as a folder name"):
        pc.get_plugin_configuration("Odd Vendor Synth", target_root=env["target"])


def test_get_configuration_without_file(env):
    result = pc.get_plugin_configuration("Archetype Gojira", target_root=env["target"])
    assert result["exists"] is False and result["parameters"] == [] and env["runner"].calls == []


def test_get_configuration_reads_slots_in_order(env):
    path = appc_at(env["target"], "Arturia", "Augmented STRINGS")
    path.parent.mkdir(parents=True)
    doc = json.loads(golden_bytes("AugStrings_regen.appc"))
    doc["groups"][0]["parameters"].reverse()  # file order must not matter, slots do
    path.write_text(json.dumps(doc), encoding="utf-8")
    result = pc.get_plugin_configuration("Augmented STRINGS", target_root=env["target"])
    assert [p["id"] for p in result["parameters"]] == [pid for pid, _ in golden_params("AugStrings_regen.appc")]


def test_broken_current_file_is_reported_and_backed_up(env):
    path = appc_at(env["target"], "Arturia", "Piano V3")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{not json")
    current = pc.get_plugin_configuration("Piano V3", target_root=env["target"])
    assert current["exists"] and "not valid JSON" in current["warnings"][0]
    result = pc.configure_plugin("Piano V3", [1], dry_run=False, target_root=env["target"])
    assert Path(result["backup"]).read_bytes() == b"{not json"


# --- parameter requests ---------------------------------------------------------------------

def test_names_ids_and_numeric_strings_resolve(env):
    result = pc.configure_plugin("Augmented STRINGS", ["Morph", "color", "9000", 3],
                                 target_root=env["target"])
    assert [p["id"] for p in result["parameters"]] == [1, 2, 9000, 3]


@pytest.mark.parametrize("request_,message", [
    (["Dynamics"], "ambiguous: ids 4, 52"),
    ([999999], "id 999999 does not exist"),
    ([100000], "cannot be configured: midi_cc"),
    ([100100], "cannot be configured: program_change"),
    ([100200], "cannot be configured: not_automatable"),
    (["Morphh"], "did you mean: Morph"),
    ([1, 1], "repeated parameters: id 1"),
    ([], "non-empty list"),
    ([True], "use an integer id or a name"),
    ([1.5], "use an integer id or a name"),
    (list(range(129)), "at most 128"),
])
def test_bad_requests_are_refused(env, request_, message):
    plugin = "Piano V3" if request_ == ["Dynamics"] else "Augmented STRINGS"
    with pytest.raises(pc.PluginConfigError, match=message.replace("(", r"\(")):
        pc.configure_plugin(plugin, request_, dry_run=False, target_root=env["target"])
    assert not env["target"].exists()


def test_duplicate_name_by_id_is_accepted_with_a_warning(env):
    result = pc.configure_plugin("Piano V3", [4, 52], target_root=env["target"])
    assert result["warnings"] == ["'Dynamics' is the name of ids 4, 52; Live shows them with the same label."]


def test_bypass_is_refused_by_id_and_by_name(env):
    with pytest.raises(pc.PluginConfigError, match="bypass"):
        pc.configure_plugin("Archetype Gojira", [773352680], target_root=env["target"])
    with pytest.raises(pc.PluginConfigError, match="no configurable parameter"):
        pc.configure_plugin("Archetype Gojira", ["Bypass"], target_root=env["target"])


# --- plugin lookup ----------------------------------------------------------------------------

def test_vst2_is_refused_everywhere(env):
    for call in (lambda: pc.list_plugin_parameters("Guitar Rig 5"),
                 lambda: pc.get_plugin_configuration("guitar rig 5"),
                 lambda: pc.configure_plugin("Guitar Rig 5", [1], target_root=env["target"])):
        with pytest.raises(pc.PluginConfigError, match="VST2 plugin"):
            call()
    assert env["runner"].calls == []


def test_lookup_rules(env):
    assert pc.find_plugin("piano v3").uid == PIANO_UID
    assert pc.find_plugin(PIANO_UID.upper()).name == "Piano V3"
    assert pc.find_plugin(f"device:vst3:instr:{PIANO_UID}").name == "Piano V3"
    with pytest.raises(pc.PluginConfigError, match="several VST3 plugins.*0001.*0002"):
        pc.find_plugin("Twin")
    assert pc.find_plugin("aaaaaaaa-0000-0000-0000-000000000002").path.endswith(os.path.join("Acme2", "Twin.vst3"))
    with pytest.raises(pc.PluginConfigError, match="Similar names: Piano V3"):
        pc.find_plugin("Piano")
    with pytest.raises(pc.PluginConfigError, match="disabled"):
        pc.find_plugin("Sleeping")
    with pytest.raises(pc.PluginConfigError, match="required"):
        pc.find_plugin("  ")


# --- listing, filters, duplicates, cache -----------------------------------------------------

def test_list_filters_and_flags(env):
    result = pc.list_plugin_parameters("Augmented STRINGS")
    assert result["total_parameters"] == 15
    assert result["configurable"] == 9
    assert result["excluded"] == {"midi_cc": 2, "bypass": 0, "program_change": 1, "not_automatable": 3}
    assert [p["id"] for p in result["parameters"]] == [1, 2, 3, 4, 5, 6, 7, 8, 9000]
    assert result["parameters"][0] == {"id": 1, "name": "Morph", "units": "dB", "steps": 0}
    assert result["plugin"]["kind"] == "instrument" and result["plugin"]["format"] == "VST3"
    full = pc.list_plugin_parameters("Augmented STRINGS", include_non_automatable=True)
    extra = {p["id"]: p for p in full["parameters"] if p.get("configurable") is False}
    assert set(extra) == {100200, 100300, 100400}
    assert extra[100200]["excluded"] == "not_automatable"
    gojira = pc.list_plugin_parameters("Archetype Gojira")
    assert gojira["excluded"]["bypass"] == 1 and gojira["excluded"]["midi_cc"] == 2


def test_list_marks_duplicate_names(env):
    result = pc.list_plugin_parameters("Piano V3")
    assert result["duplicate_names"] == {"Dynamics": [4, 52]}
    flagged = [p["id"] for p in result["parameters"] if p.get("duplicate_name")]
    assert sorted(flagged) == [4, 52]


def test_list_truncates_and_checks_max_items(env):
    result = pc.list_plugin_parameters("Piano V3", max_items=10)
    assert result["returned"] == 10 and result["truncated"] is True and len(result["parameters"]) == 10
    for bad in (0, 1001, True, "5"):
        with pytest.raises(ValueError, match="max_items"):
            pc.list_plugin_parameters("Piano V3", max_items=bad)


def test_cache_is_used_until_the_module_changes(env):
    runner = env["runner"]
    first = pc.list_plugin_parameters("Piano V3")
    cache_file = env["local"] / "ableton-mcp-jj" / "cache" / "plugin-params" / f"1854f60-6806e1b6-{PIANO_UID}.json"
    assert first["cache"] == {"hit": False, "file": str(cache_file)} and cache_file.is_file()
    assert runner.calls[0]["cid"] == PIANO_UID and runner.calls[0]["name"] == "Piano V3"
    assert runner.calls[0]["timeout"] == pc.WORKER_TIMEOUT_S
    second = pc.list_plugin_parameters("Piano V3")
    assert second["cache"]["hit"] is True and len(runner.calls) == 1
    assert second["parameters"] == first["parameters"]
    plugin_file = Path(pc.find_plugin("Piano V3").path)
    plugin_file.write_bytes(b"updated plugin binary")
    third = pc.list_plugin_parameters("Piano V3")
    assert third["cache"]["hit"] is False and len(runner.calls) == 2


def test_corrupt_cache_is_rebuilt(env):
    first = pc.list_plugin_parameters("Piano V3")
    Path(first["cache"]["file"]).write_text("{broken", encoding="utf-8")
    again = pc.list_plugin_parameters("Piano V3")
    assert again["cache"]["hit"] is False and len(env["runner"].calls) == 2
    assert json.loads(Path(again["cache"]["file"]).read_text(encoding="utf-8"))["schema"] == pc.CACHE_SCHEMA


def test_cache_key_without_fingerprint_hashes_path_and_mtime(env):
    ref = pc.find_plugin("No Print")
    key = pc.cache_key(ref)
    assert key.endswith("-" + ref.uid) and len(key.split("-")[0]) == 16
    os.utime(ref.path, ns=(1, 1))
    assert pc.cache_key(ref) != key


def test_module_stat_reads_the_binary_inside_a_bundle(tmp_path):
    bundle = tmp_path / "Bundle.vst3"
    binary = bundle / "Contents" / "x86_64-win" / "Bundle.vst3"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"12345")
    assert pc._module_stat(str(bundle))["size"] == 5
    assert pc._module_stat(str(tmp_path / "missing.vst3")) is None


def test_worker_reporting_another_class_is_refused(env):
    env["payloads"][PIANO_UID]["uid"] = AUG_UID
    with pytest.raises(pc.WorkerError, match="refusing to mix"):
        pc.list_plugin_parameters("Piano V3")


# --- the worker runner (subprocess faked) ------------------------------------------------------

class FakePopen:
    instances = []

    def __init__(self, command, **kwargs):
        self.command, self.kwargs = command, kwargs
        self.pid, self.returncode = 4242, None
        FakePopen.instances.append(self)

    def communicate(self, timeout=None):
        self.returncode = FakePopen.returncode_value
        return FakePopen.stdout, FakePopen.stderr

    def poll(self):
        return self.returncode


@pytest.fixture
def fake_popen(monkeypatch):
    if not ON_WINDOWS:
        monkeypatch.setattr(pc.sys, "platform", "win32")
    FakePopen.instances = []
    FakePopen.stdout, FakePopen.stderr, FakePopen.returncode_value = b"", b"", 0
    monkeypatch.setattr(pc.subprocess, "Popen", FakePopen)
    return FakePopen


def test_runner_command_and_output_parsing(fake_popen):
    body = {"ok": True, "uid": "u-1", "parameters": [{"id": 1, "title": "A"}]}
    fake_popen.stdout = (b"noise printed by the plugin\r\n" + pc.WORKER_OUTPUT_PREFIX.encode()
                         + json.dumps(body).encode() + b"\r\n")
    result = pc.run_vst3_worker(r"C:\VST3\A.vst3", cid="u-1", name="A", timeout=7)
    assert result == body
    proc = fake_popen.instances[0]
    assert proc.command == [sys.executable, "-I", str(pc.WORKER_SCRIPT), r"C:\VST3\A.vst3",
                            "--cid", "u-1", "--name", "A"]
    assert proc.kwargs["stdin"] is subprocess.DEVNULL
    assert proc.kwargs["stdout"] is subprocess.PIPE and proc.kwargs["stderr"] is subprocess.PIPE


def test_runner_reports_a_crash(fake_popen):
    fake_popen.returncode_value, fake_popen.stderr = 3221225477, b"access violation"
    with pytest.raises(pc.WorkerError, match="exited with code 3221225477.*access violation"):
        pc.run_vst3_worker("p")


def test_runner_reports_worker_errors(fake_popen):
    fake_popen.stdout = pc.WORKER_OUTPUT_PREFIX.encode() + b'{"ok": false, "error": "LookupError: no class"}\n'
    with pytest.raises(pc.WorkerError, match="no class"):
        pc.run_vst3_worker("p")
    fake_popen.stdout = pc.WORKER_OUTPUT_PREFIX.encode() + b"{oops\n"
    with pytest.raises(pc.WorkerError, match="unreadable JSON"):
        pc.run_vst3_worker("p")
    fake_popen.stdout = pc.WORKER_OUTPUT_PREFIX.encode() + b'{"ok": true}\n'
    with pytest.raises(pc.WorkerError, match="no parameter list"):
        pc.run_vst3_worker("p")


def test_runner_refuses_other_platforms(monkeypatch):
    monkeypatch.setattr(pc.sys, "platform", "darwin")
    with pytest.raises(pc.WorkerError, match="only supported on Windows"):
        pc.run_vst3_worker("p")


def _alive(pid):
    """Process still running? (Windows API; no signal is ever sent.)"""
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


@pytest.mark.skipif(not ON_WINDOWS, reason="process-tree kill is Windows-specific")
def test_timeout_kills_the_worker_and_its_children(tmp_path):
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text(textwrap.dedent("""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        open(sys.argv[1], "w").write(str(child.pid))
        time.sleep(120)
    """), encoding="utf-8")
    pid_file = tmp_path / "grandchild.pid"
    started = time.monotonic()
    with pytest.raises(pc.WorkerTimeout, match="did not finish in 3 s") as caught:
        pc.run_vst3_worker(pid_file, timeout=3, worker=sleeper)
    assert time.monotonic() - started < 30
    assert caught.value.returncode is not None and not _alive(caught.value.pid)
    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(grandchild)


@pytest.mark.skipif(not ON_WINDOWS, reason="the real worker only runs on Windows")
def test_real_worker_reports_a_missing_plugin(tmp_path):
    with pytest.raises(pc.WorkerError, match="plugin file not found"):
        pc.run_vst3_worker(tmp_path / "Nope.vst3", timeout=30)


def test_server_process_never_imports_the_worker():
    code = "import sys, MCP_Server.server; print('MCP_Server.vst3_worker' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=120)
    assert out.stdout.strip().splitlines()[-1] == "False", out.stderr[-500:]


# --- the worker module itself (pure helpers only; nothing is loaded) ------------------------------

def test_worker_abi_layout():
    assert ctypes.sizeof(vst3_worker.PClassInfo) == 116
    if ON_WINDOWS:  # String128 is UTF-16: c_wchar must be 2 bytes
        assert ctypes.sizeof(vst3_worker.ParameterInfo) == 792
    assert vst3_worker.guid_text(vst3_worker.IID_IComponent) == "e831ff31-f2d5-4301-928e-bbee25697802"
    assert vst3_worker.OUTPUT_PREFIX == pc.WORKER_OUTPUT_PREFIX


def test_worker_arguments_and_class_choice():
    assert vst3_worker.parse_args(["p.vst3", "--cid", "U", "--name", "N"]) == ("p.vst3", {"cid": "U", "name": "N"})
    with pytest.raises(SystemExit):
        vst3_worker.parse_args(["p.vst3", "--cid"])
    with pytest.raises(SystemExit):
        vst3_worker.parse_args([])
    classes = [({"uid": "c-0", "category": "Component Controller Class", "name": "Ctl"}, b""),
               ({"uid": "A-1", "category": "Audio Module Class", "name": "Synth"}, b"1"),
               ({"uid": "a-2", "category": "Audio Module Class", "name": "Synth FX"}, b"2")]
    assert vst3_worker.pick_class(classes, cid="a-1")[1] == b"1"
    assert vst3_worker.pick_class(classes, name="Synth FX")[1] == b"2"
    assert vst3_worker.pick_class(classes)[1] == b"1"
    with pytest.raises(LookupError, match="Synth A-1"):
        vst3_worker.pick_class(classes, cid="zz")
    with pytest.raises(LookupError, match="no Audio Module Class"):
        vst3_worker.pick_class(classes[:1])


def test_worker_resolves_bundles(tmp_path):
    bundle = tmp_path / "Thing.vst3"
    binary = bundle / "Contents" / "x86_64-win" / "Thing.vst3"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"x")
    assert vst3_worker.resolve_binary(str(bundle)) == str(binary)
    single = tmp_path / "Single.vst3"
    single.write_bytes(b"x")
    assert vst3_worker.resolve_binary(str(single)) == str(single)
    with pytest.raises(FileNotFoundError):
        vst3_worker.resolve_binary(str(tmp_path / "missing.vst3"))


# --- MCP tools ------------------------------------------------------------------------------------

def call(mcp, name, **arguments):
    result = asyncio.run(mcp.call_tool(name, arguments))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


@pytest.fixture
def mcp():
    server = FastMCP("plugins-test")
    tools_plugins.register(server)
    return server


def test_tools_annotations_and_schema(mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name in ("list_plugin_parameters", "get_plugin_configuration"):
        assert tools[name].annotations.readOnlyHint is True
    write = tools["configure_plugin"]
    assert write.annotations.readOnlyHint is False
    assert "DRY RUN BY DEFAULT" in write.description
    props = write.inputSchema["properties"]
    assert set(props) == {"plugin", "parameters", "dry_run", "target_root"}
    assert props["dry_run"]["default"] is True
    assert set(tools["list_plugin_parameters"].inputSchema["properties"]) == {
        "plugin", "include_non_automatable", "max_items"}


def test_tools_end_to_end(env, mcp):
    listed = call(mcp, "list_plugin_parameters", plugin="Archetype Gojira", max_items=3)
    assert listed["returned"] == 3 and listed["truncated"] is True
    preview = call(mcp, "configure_plugin", plugin="Archetype Gojira", parameters=["Input Gain", 873230368])
    assert preview["status"] == "would-create" and not Path(preview["path"]).exists()
    assert preview["path"] == str(appc_at(env["library"], "Neural DSP", "Archetype Gojira"))
    written = call(mcp, "configure_plugin", plugin="Archetype Gojira", parameters=[1706566249],
                   dry_run=False, target_root=str(env["target"]))
    assert written["status"] == "created" and Path(written["path"]).is_file()
    current = call(mcp, "get_plugin_configuration", plugin="Archetype Gojira")
    assert current["exists"] is False  # the User Library was not touched
    with pytest.raises(ToolError, match="VST2"):
        call(mcp, "configure_plugin", plugin="Guitar Rig 5", parameters=[1])
    with pytest.raises(ToolError, match="ambiguous"):
        call(mcp, "configure_plugin", plugin="Piano V3", parameters=["Dynamics"])


def test_server_registers_plugin_tools():
    import MCP_Server.server as server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"list_plugin_parameters", "get_plugin_configuration", "configure_plugin"} <= names
