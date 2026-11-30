"""ableton-mcp-jj-install against a simulated User Library (tmp_path only).

Discovery is pointed at a fake home and a fake %APPDATA%, so the real User
Library and Live preferences are never read or written.
"""

import datetime
import os
import sys

import pytest

from MCP_Server import remote_script_install as installer

NOW = datetime.datetime(2026, 11, 30, 10, 15, 0)
STAMP = ".bak-20261130-101500"


@pytest.fixture
def bundled_bytes():
    return installer.bundled_remote_script_init().read_bytes()


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    """Fake home + %APPDATA% with a default User Library, and the stock
    AbletonMCP script already installed next to where ours goes."""
    home = tmp_path / "home"
    appdata = tmp_path / "AppData" / "Roaming"
    library = home / "Documents" / "Ableton" / "User Library"
    remote_scripts = library / "Remote Scripts"
    stock = remote_scripts / "AbletonMCP"
    stock.mkdir(parents=True)
    (stock / "__init__.py").write_text("# stock AbletonMCP 1.8.1\n")
    appdata.mkdir(parents=True)
    monkeypatch.setattr(installer.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("ABLETON_MCP_SKIP_SCRIPT_INSTALL", raising=False)
    return {"home": home, "appdata": appdata, "library": library,
            "remote_scripts": remote_scripts, "stock": stock}


def _stock_untouched(env):
    assert sorted(p.name for p in env["stock"].iterdir()) == ["__init__.py"]
    assert (env["stock"] / "__init__.py").read_text() == "# stock AbletonMCP 1.8.1\n"


def test_discovers_default_library_without_real_paths(fake_env):
    assert installer.discover_user_library_remote_script_dirs() == [fake_env["remote_scripts"]]


@pytest.mark.skipif(sys.platform != "win32", reason="Library.cfg lookup under %APPDATA% is Windows-only")
def test_discovers_relocated_library_from_library_cfg(fake_env, tmp_path):
    custom_parent = tmp_path / "D_drive" / "Music"
    (custom_parent / "User Library").mkdir(parents=True)
    prefs = fake_env["appdata"] / "Ableton" / "Live 12.2.2" / "Preferences"
    prefs.mkdir(parents=True)
    (prefs / "Library.cfg").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><Ableton><ContentLibrary>'
        '<UserLibrary><LibraryProject>'
        f'<ProjectPath Value="{custom_parent}" /><ProjectName Value="User Library" />'
        '</LibraryProject></UserLibrary></ContentLibrary></Ableton>'
    )
    found = installer.discover_user_library_remote_script_dirs()
    assert found[0] == custom_parent / "User Library" / "Remote Scripts"
    assert fake_env["remote_scripts"] in found


def test_fresh_install_writes_only_the_jj_folder(fake_env, bundled_bytes):
    [result] = installer.install_remote_script(now=NOW)
    dest = fake_env["remote_scripts"] / "AbletonMCP_JJ" / "__init__.py"
    assert result["status"] == "installed"
    assert result["path"] == str(dest)
    assert result["backup"] is None
    assert dest.read_bytes() == bundled_bytes
    assert sorted(p.name for p in dest.parent.iterdir()) == ["__init__.py"]
    _stock_untouched(fake_env)


def test_reinstall_of_same_version_is_unchanged_without_backup(fake_env):
    installer.install_remote_script(now=NOW)
    [result] = installer.install_remote_script(now=NOW)
    assert result["status"] == "unchanged"
    assert sorted(p.name for p in (fake_env["remote_scripts"] / "AbletonMCP_JJ").iterdir()) == ["__init__.py"]


def test_update_keeps_dated_backup_of_previous_version(fake_env, bundled_bytes):
    dest_dir = fake_env["remote_scripts"] / "AbletonMCP_JJ"
    dest_dir.mkdir()
    (dest_dir / "__init__.py").write_text("# older AbletonMCP_JJ\n")
    (dest_dir / "port.txt").write_text("9900\n")

    [result] = installer.install_remote_script(now=NOW)

    backup = dest_dir / ("__init__.py" + STAMP)
    assert result["status"] == "updated"
    assert result["backup"] == str(backup)
    assert backup.read_text() == "# older AbletonMCP_JJ\n"
    assert (dest_dir / "__init__.py").read_bytes() == bundled_bytes
    assert (dest_dir / "port.txt").read_text() == "9900\n"  # never touched
    _stock_untouched(fake_env)


def test_backup_never_overwrites_an_earlier_backup(fake_env):
    dest_dir = fake_env["remote_scripts"] / "AbletonMCP_JJ"
    dest_dir.mkdir()
    (dest_dir / ("__init__.py" + STAMP)).write_text("# first backup\n")
    (dest_dir / "__init__.py").write_text("# local edit\n")

    [result] = installer.install_remote_script(now=NOW)

    assert result["backup"] == str(dest_dir / ("__init__.py" + STAMP + "-1"))
    assert (dest_dir / ("__init__.py" + STAMP)).read_text() == "# first backup\n"
    assert (dest_dir / ("__init__.py" + STAMP + "-1")).read_text() == "# local edit\n"


def test_dry_run_writes_nothing(fake_env):
    before = sorted(str(p) for p in fake_env["home"].rglob("*"))
    [result] = installer.install_remote_script(dry_run=True, now=NOW)
    assert result["status"] == "would-install"
    assert sorted(str(p) for p in fake_env["home"].rglob("*")) == before

    dest_dir = fake_env["remote_scripts"] / "AbletonMCP_JJ"
    dest_dir.mkdir()
    (dest_dir / "__init__.py").write_text("# older\n")
    [result] = installer.install_remote_script(dry_run=True, now=NOW)
    assert result["status"] == "would-update"
    assert result["backup"] == str(dest_dir / ("__init__.py" + STAMP))
    assert sorted(p.name for p in dest_dir.iterdir()) == ["__init__.py"]
    assert (dest_dir / "__init__.py").read_text() == "# older\n"


@pytest.mark.parametrize("bad_target", [
    ("AbletonMCP",),
    ("abletonmcp",),
    ("ABLETONMCP", "nested"),
])
def test_refuses_targets_inside_the_stock_folder(fake_env, bad_target):
    target = fake_env["remote_scripts"].joinpath(*bad_target)
    [result] = installer.install_remote_script(target, now=NOW)
    assert result["status"] == "refused"
    assert "AbletonMCP" in result["detail"] or "abletonmcp" in result["detail"].lower()
    _stock_untouched(fake_env)
    assert not (fake_env["stock"] / "AbletonMCP_JJ").exists()


def test_refuses_if_folder_name_were_ever_the_stock_one(fake_env, monkeypatch):
    for name in ("AbletonMCP", "abletonMCP"):
        monkeypatch.setattr(installer, "REMOTE_SCRIPT_FOLDER_NAME", name)
        [result] = installer.install_remote_script(now=NOW)
        assert result["status"] == "refused"
    _stock_untouched(fake_env)


def test_refuses_a_link_that_points_at_the_stock_folder(fake_env):
    link = fake_env["remote_scripts"] / "AbletonMCP_JJ"
    try:
        os.symlink(fake_env["stock"], link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if sys.platform != "win32":
            pytest.skip("cannot create a directory symlink here")
        import _winapi
        try:
            _winapi.CreateJunction(str(fake_env["stock"]), str(link))
        except OSError:
            pytest.skip("cannot create a symlink or junction here")
    [result] = installer.install_remote_script(now=NOW)
    assert result["status"] == "refused"
    _stock_untouched(fake_env)


def test_skip_env_still_respected(fake_env, monkeypatch):
    monkeypatch.setenv("ABLETON_MCP_SKIP_SCRIPT_INSTALL", "1")
    [result] = installer.install_remote_script(now=NOW)
    assert result["status"] == "skipped"
    assert not (fake_env["remote_scripts"] / "AbletonMCP_JJ").exists()


def test_no_library_found_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(installer.Path, "home", classmethod(lambda cls: tmp_path / "empty_home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "no_appdata"))
    monkeypatch.delenv("ABLETON_MCP_SKIP_SCRIPT_INSTALL", raising=False)
    [result] = installer.install_remote_script()
    assert result["status"] == "error"


# ------------------------------------------------------------------- CLI

def test_cli_list_targets_shows_destination_folder(fake_env, capsys):
    assert installer.main(["--list-targets"]) == 0
    out = capsys.readouterr().out
    assert str(fake_env["remote_scripts"] / "AbletonMCP_JJ") in out
    assert not (fake_env["remote_scripts"] / "AbletonMCP_JJ").exists()


def test_cli_list_targets_flags_a_protected_target(fake_env, capsys):
    assert installer.main(["--list-targets", "--target", str(fake_env["stock"])]) == 0
    assert "refused" in capsys.readouterr().out


def test_cli_dry_run(fake_env, capsys):
    assert installer.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would-install" in out
    assert "nothing was written" in out
    assert not (fake_env["remote_scripts"] / "AbletonMCP_JJ").exists()


def test_cli_install_and_refusal_exit_codes(fake_env, capsys):
    assert installer.main([]) == 0
    assert "AbletonMCP_JJ" in capsys.readouterr().out
    assert installer.main(["--target", str(fake_env["stock"])]) == 1
    assert "refused" in capsys.readouterr().out
    _stock_untouched(fake_env)
