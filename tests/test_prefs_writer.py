"""Tests for writing Preferences.cfg. Synthetic files only (see test_live_prefs)."""
import asyncio
import json

import pytest

from MCP_Server import browser_writer as bw
from MCP_Server import live_prefs as lp
from MCP_Server import prefs_writer as pw
from test_live_prefs import FakeMCP, SECRETS, build

ARM = "PreferenceMembers.SongPrefData.ExclusiveArm"
COUNT = "PreferenceMembers.SongPrefData.CountInInBars"
closed = lambda: []  # noqa: E731


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = build()
    hashes = lp.type_hashes(lp.parse_raw(data).schema)
    monkeypatch.setattr(lp, "KNOWN_TYPE_HASHES", {"12.2.2": hashes})
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    cfg = tmp_path / "Ableton" / "Live 12.2.2" / "Preferences" / "Preferences.cfg"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(data)
    return cfg, data


def values(cfg):
    return dict(lp.iter_leaves(lp.parse(cfg.read_bytes())["values"]))


def test_encode_is_the_inverse_of_parse():
    data = build()
    assert pw.encode(lp.parse_raw(data)) == data


def test_raw_paths_match_the_reader_and_skip_secrets():
    raw = lp.parse_raw(build())
    shown = dict(lp.iter_leaves(lp.compact(raw)))
    leaves = list(pw.iter_raw_leaves(raw))
    assert len(leaves) > 20
    for leaf in leaves:
        if leaf.code in (lp.BOOL, lp.INT32, lp.STRING):
            assert shown[leaf.path] == leaf.value, leaf.path
    text = repr([leaf.value for leaf in leaves])
    assert not any(secret in text for secret in SECRETS)


def test_dry_run_is_the_default_and_writes_nothing(env, tmp_path):
    cfg, data = env
    result = pw.set_preferences({ARM: False}, live_check=lambda: ["Live"])
    assert result["dry_run"] and not result["written"] and result["live_running"] == ["Live"]
    assert result["changes"] == [{"path": ARM, "from": True, "to": False, "changed": True}]
    assert cfg.read_bytes() == data and not (tmp_path / "local").exists()


def test_apply_changes_only_what_was_asked_and_restore_undoes_it(env):
    cfg, data = env
    before = values(cfg)
    result = pw.set_preferences({ARM: False, COUNT: 2, "GuiScalingFactor": 125}, False, live_check=closed)
    after = values(cfg)
    assert result["written"]
    assert {k for k in after if after[k] != before[k]} == {ARM, COUNT, "GuiScalingFactor"}
    assert (after[ARM], after[COUNT], after["GuiScalingFactor"]) == (False, 2, 125.0)

    preview = pw.restore_preferences(result["backup_dir"], live_check=closed)
    assert preview["differs"] and not preview["restored"] and cfg.read_bytes() != data
    restored = pw.restore_preferences(result["backup_dir"], False, live_check=closed)
    assert restored["restored"] and cfg.read_bytes() == data
    assert restored["safety_backup"] != result["backup_dir"]


def test_refused_while_live_runs(env):
    cfg, data = env
    with pytest.raises(bw.LiveRunningError):
        pw.set_preferences({ARM: False}, False, live_check=lambda: ["Ableton Index.exe"])
    assert cfg.read_bytes() == data


@pytest.mark.parametrize("changes", [
    {}, [], {"DocumentPath": "x"}, {"PreferenceMembers.SongPrefData.ApiToken": "x"},
    {"PreferenceMembers.SongPrefData.MetronomePreset": "x"}, {ARM: 1}, {ARM: "true"}, {ARM + ".Value": True},
    {COUNT: 4}, {COUNT: True}, {"GuiScalingFactor": 500}, {"GuiScalingFactor": float("nan")},
    {"SongAgent.MidiIO.Preferences.InDevicePrefs[99].TrackOnOff": True}, {ARM: False, "ShowAllFiles": True}])
def test_refused_changes(env, changes):
    cfg, data = env
    with pytest.raises(pw.PrefsWriteError):
        pw.set_preferences(changes, False, live_check=closed)
    assert cfg.read_bytes() == data


def test_refuses_an_unknown_format(env, monkeypatch):
    cfg, data = env
    known = dict(lp.KNOWN_TYPE_HASHES["12.2.2"], SongPrefData="000000000000")
    monkeypatch.setattr(lp, "KNOWN_TYPE_HASHES", {"12.2.2": known})
    with pytest.raises(pw.PrefsWriteError, match="SongPrefData"):
        pw.set_preferences({ARM: False}, False, live_check=closed)
    cfg.write_bytes(data + b"\x00")
    with pytest.raises(pw.PrefsWriteError, match="does not understand"):
        pw.set_preferences({ARM: False}, False, live_check=closed)


def test_same_value_writes_nothing(env, tmp_path):
    result = pw.set_preferences({ARM: True}, False, live_check=closed)
    assert not result["written"] and not (tmp_path / "local").exists()


def test_failed_write_puts_the_file_back(env, monkeypatch):
    cfg, data = env
    real = bw.atomic_write_bytes

    def broken(path, content):
        if content == data:
            return real(path, content)
        cfg.write_bytes(b"half")
        raise OSError("disk")

    monkeypatch.setattr(bw, "atomic_write_bytes", broken)
    with pytest.raises(OSError):
        pw.set_preferences({ARM: False}, False, live_check=closed)
    assert cfg.read_bytes() == data


def test_restore_refuses_other_backups(env, tmp_path):
    cfg, _ = env
    other = bw.create_backup([cfg], "x")
    for folder in (other, tmp_path, tmp_path / "nothing"):
        with pytest.raises(pw.PrefsWriteError):
            pw.restore_preferences(folder, False, live_check=closed)
    good = bw.create_backup([cfg], "x", prefix=pw.BACKUP_PREFIX)
    (good / "Preferences.cfg").write_bytes(b"tampered")
    with pytest.raises(pw.PrefsWriteError, match="manifest"):
        pw.restore_preferences(good, False, live_check=closed)
    manifest = json.loads((good / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["original"] = str(tmp_path / "Preferences.cfg")
    (good / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(pw.PrefsWriteError, match="outside"):
        pw.restore_preferences(good, False, live_check=closed)


def test_tools(env, monkeypatch):
    from mcp.server.fastmcp.exceptions import ToolError
    from MCP_Server import tools_prefs
    monkeypatch.setattr(bw, "running_live_processes", closed)
    fake = FakeMCP()
    tools_prefs.register(fake)
    tool, description = fake.tools["set_live_preferences"]
    assert "ExclusiveArm" in description
    assert json.loads(asyncio.run(tool({ARM: False})))["written"] is False
    done = json.loads(asyncio.run(tool({ARM: False}, dry_run=False)))
    assert done["written"] and values(env[0])[ARM] is False
    restore = fake.tools["restore_live_preferences"][0]
    assert json.loads(asyncio.run(restore(done["backup_dir"], dry_run=False)))["restored"]
    with pytest.raises(ToolError):
        asyncio.run(tool({"DocumentPath": "x"}))
