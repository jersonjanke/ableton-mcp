"""This fork must run next to the stock AbletonMCP Remote Script (port 9877).

Pins the identity that keeps the two apart: Control Surface / folder name
AbletonMCP_JJ, default port 9878 on both sides, the optional port.txt
override, the package/entry-point names, and the removal of telemetry and
dataset collection. No Ableton, no network.
"""

import asyncio
import importlib.util
import os
from pathlib import Path

import pytest

import MCP_Server.server as server
from MCP_Server import remote_script_install
from tests.test_remote_script_bridge import _load_script_module, make_instance

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rs():
    return _load_script_module()


# ------------------------------------------------------------ ports and names

def test_remote_script_defaults_to_9878_on_loopback(rs, monkeypatch):
    monkeypatch.delenv("ABLETON_MCP_HOST", raising=False)
    assert rs.DEFAULT_PORT == 9878
    assert _load_script_module(fresh=True).HOST == "127.0.0.1"


def test_server_defaults_to_9878():
    assert server.DEFAULT_ABLETON_PORT == 9878
    if "ABLETON_PORT" not in os.environ:
        assert server.ABLETON_PORT == 9878


def test_identity_names_agree(rs):
    assert rs.SCRIPT_NAME == "AbletonMCP_JJ"
    assert remote_script_install.REMOTE_SCRIPT_FOLDER_NAME == "AbletonMCP_JJ"
    assert server.CONTROL_SURFACE_NAME == "AbletonMCP_JJ"
    assert server.mcp.name == "AbletonMCP_JJ"


def test_handshake_reports_fork_name_and_port(rs):
    inst = make_instance(rs)
    info = inst._get_script_info()
    assert info["name"] == "AbletonMCP_JJ"
    assert info["port"] == 9878
    inst._port = 9901
    assert inst._get_script_info()["port"] == 9901


def test_server_socket_binds_the_resolved_port(rs, monkeypatch):
    bound = []

    class FakeServerSocket(object):
        def setsockopt(self, *args):
            pass

        def bind(self, address):
            bound.append(address)

        def listen(self, backlog):
            pass

        def settimeout(self, timeout):
            pass

        def accept(self):
            raise OSError("closed")

        def close(self):
            pass

    monkeypatch.setattr(rs.socket, "socket", lambda *args: FakeServerSocket())
    inst = make_instance(rs)
    inst._port = 9902
    inst.start_server()
    inst.running = False
    inst.server_thread.join(2.0)
    assert bound == [(rs.HOST, 9902)]


# ------------------------------------------------------------------ port.txt

def test_port_file_missing_uses_default_silently(rs, tmp_path):
    assert rs.read_port_file(str(tmp_path)) == (9878, None)


@pytest.mark.parametrize("content,expected", [
    (b"9900", 9900),
    (b"  9901\r\n", 9901),
    (b"\xef\xbb\xbf9902\r\n", 9902),  # UTF-8 BOM, as Notepad may save it
    (b"1024", 1024),
    (b"65535", 65535),
])
def test_port_file_valid_values(rs, tmp_path, content, expected):
    (tmp_path / "port.txt").write_bytes(content)
    port, message = rs.read_port_file(str(tmp_path))
    assert port == expected
    assert "Using port %d" % expected in message


@pytest.mark.parametrize("content", [
    b"", b"   \n", b"abc", b"9878.0", b"-9878", b"0x2696", b"98 78",
    b"1023", b"65536", b"99999", b"0", b"\xff\xfe9\x009\x00",
    b"9" * 100,
])
def test_port_file_invalid_falls_back_with_message(rs, tmp_path, content):
    (tmp_path / "port.txt").write_bytes(content)
    port, message = rs.read_port_file(str(tmp_path))
    assert port == 9878
    assert "using default port 9878" in message


def test_port_file_unreadable_falls_back(rs, tmp_path):
    (tmp_path / "port.txt").mkdir()  # a directory cannot be opened as a file
    port, message = rs.read_port_file(str(tmp_path))
    assert port == 9878
    assert "using default port 9878" in message


def test_init_reads_port_file_next_to_the_script(tmp_path, monkeypatch):
    """The installed script reads port.txt from its own folder and logs why."""
    script_dir = tmp_path / "AbletonMCP_JJ"
    script_dir.mkdir()
    script = script_dir / "__init__.py"
    script.write_bytes((REPO_ROOT / "AbletonMCP_Remote_Script" / "__init__.py").read_bytes())
    (script_dir / "port.txt").write_text("not-a-port")
    _load_script_module()  # installs the _Framework stub
    spec = importlib.util.spec_from_file_location("ableton_mcp_jj_port_test", str(script))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    logs, shown = [], []
    monkeypatch.setattr(module.AbletonMCP, "log_message", lambda self, msg: logs.append(msg), raising=False)
    monkeypatch.setattr(module.AbletonMCP, "show_message", lambda self, msg: shown.append(msg), raising=False)
    monkeypatch.setattr(module.AbletonMCP, "song", lambda self: None, raising=False)
    monkeypatch.setattr(module.AbletonMCP, "start_server", lambda self: None)
    inst = module.AbletonMCP(None)
    assert inst._port == 9878
    assert any("AbletonMCP_JJ: Ignoring" in line and "port.txt" in line for line in logs)
    assert shown == ["AbletonMCP_JJ: Listening for commands on port 9878"]

    (script_dir / "port.txt").write_text("9911\n")
    inst = module.AbletonMCP(None)
    assert inst._port == 9911
    assert shown[-1] == "AbletonMCP_JJ: Listening for commands on port 9911"


# ------------------------------------------------------- package and tools

def test_package_metadata_and_entry_points():
    tomllib = pytest.importorskip("tomllib")
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["name"] == "ableton-mcp-jj"
    assert project["version"] == "1.5.0+jj.1"
    assert project["scripts"] == {
        "ableton-mcp-jj": "MCP_Server.server:main",
        "ableton-mcp-jj-install": "MCP_Server.remote_script_install:main",
    }
    assert not any("supabase" in dep for dep in project["dependencies"])
    assert "MCP_Server.dataset" not in data["tool"]["setuptools"]["packages"]
    from MCP_Server import __version__
    assert __version__ == project["version"]


REMOVED_TOOLS = {
    "set_dataset_consent", "submit_intent", "rate_last_action",
    "prefer_candidate", "reject_last_action", "record_audition",
}


def test_dataset_tools_are_gone_and_no_tool_asks_for_the_prompt():
    tools = asyncio.run(server.mcp.list_tools())
    names = {tool.name for tool in tools}
    assert not names & REMOVED_TOOLS
    assert len(tools) == 58
    assert [t.name for t in tools if "user_prompt" in (t.inputSchema.get("properties") or {})] == []


@pytest.mark.parametrize("module", [
    "MCP_Server.telemetry", "MCP_Server.telemetry_decorator", "MCP_Server.dataset",
])
def test_telemetry_modules_are_gone(module):
    assert importlib.util.find_spec(module) is None


def test_remote_script_has_no_passive_collection(rs):
    assert "drain_passive_events" not in rs.SCRIPT_CAPABILITIES
    assert "passive_listeners" not in make_instance(rs)._get_script_info()
    for name in ("_drain_passive_events", "_setup_passive_listeners", "_enqueue_passive"):
        assert not hasattr(rs.AbletonMCP, name)
    inst = make_instance(rs)
    response = inst._execute_command({"type": "drain_passive_events", "params": {}})
    assert response["status"] == "error"


def test_doctor_is_a_subcommand_of_the_server_entry_point(monkeypatch):
    import MCP_Server.doctor as doctor
    seen = []
    monkeypatch.setattr(doctor, "main", lambda argv: seen.append(argv) or 7)
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: pytest.fail("server must not start"))
    assert server.main(["doctor", "--port", "12345"]) == 7
    assert seen == [["--port", "12345"]]
