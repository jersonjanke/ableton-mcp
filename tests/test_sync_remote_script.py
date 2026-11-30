"""tools/sync_remote_script.py keeps the bundled Remote Script identical."""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def sync_tool():
    spec = importlib.util.spec_from_file_location(
        "sync_remote_script_under_test", REPO_ROOT / "tools" / "sync_remote_script.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_repository_copies_are_in_sync(sync_tool):
    """Fails whenever the bundled copy drifts from the canonical script:
    run `python tools/sync_remote_script.py` after editing the Remote Script."""
    assert sync_tool.SOURCE == REPO_ROOT / "AbletonMCP_Remote_Script" / "__init__.py"
    assert sync_tool.BUNDLED == (
        REPO_ROOT / "MCP_Server" / "bundled_ableton_remote_script" / "AbletonMCP_init.py")
    assert sync_tool.in_sync(), "bundled Remote Script differs; run tools/sync_remote_script.py"


def test_sync_copies_bytes_exactly(sync_tool, tmp_path):
    source = tmp_path / "src.py"
    bundled = tmp_path / "bundle" / "AbletonMCP_init.py"
    source.write_bytes(b"# caf\xc3\xa9\r\nSCRIPT_VERSION = '1'\n")
    assert not sync_tool.in_sync(source, bundled)
    assert sync_tool.sync(source, bundled) is True
    assert bundled.read_bytes() == source.read_bytes()
    assert sync_tool.sync(source, bundled) is False  # already in sync


def test_sync_detects_drift(sync_tool, tmp_path):
    source = tmp_path / "src.py"
    bundled = tmp_path / "bundled.py"
    source.write_text("A = 1\n")
    bundled.write_text("A = 2\n")
    assert not sync_tool.in_sync(source, bundled)
    sync_tool.sync(source, bundled)
    assert sync_tool.in_sync(source, bundled)


def test_check_mode_exit_codes(sync_tool, tmp_path, monkeypatch, capsys):
    source = tmp_path / "src.py"
    bundled = tmp_path / "bundled.py"
    source.write_text("A = 1\n")
    bundled.write_text("A = 2\n")
    monkeypatch.setattr(sync_tool, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync_tool, "SOURCE", source)
    monkeypatch.setattr(sync_tool, "BUNDLED", bundled)
    assert sync_tool.main(["--check"]) == 1
    assert bundled.read_text() == "A = 2\n"  # --check never writes
    assert sync_tool.main([]) == 0
    assert sync_tool.main(["--check"]) == 0
    assert bundled.read_text() == "A = 1\n"


def test_missing_source_is_an_error(sync_tool, tmp_path):
    with pytest.raises(FileNotFoundError):
        sync_tool.sync(tmp_path / "missing.py", tmp_path / "out.py")
