"""`ableton-mcp-jj doctor` against fake sockets: no Live, no real ports."""

import json
import socket

import pytest

import MCP_Server.doctor as doctor
import MCP_Server.script_handshake as script_handshake
from MCP_Server.remote_script_install import EXPECTED_REMOTE_SCRIPT_VERSION


@pytest.fixture(autouse=True)
def _isolated_handshake_cache(monkeypatch):
    """handshake() caches what it saw; keep that from leaking into other tests."""
    monkeypatch.setattr(script_handshake, "_script_info", None)
    monkeypatch.setattr(script_handshake, "_handshake_done", False)


class FakeSocket:
    """Answers each command with the next canned reply (bytes or exception)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.timeouts = []
        self.closed = False
        self._pending = b""

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def sendall(self, data):
        self.sent.append(json.loads(data.decode("utf-8")))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            self._pending = reply
        else:
            self._pending = reply

    def recv(self, size):
        if isinstance(self._pending, Exception):
            raise self._pending
        chunk, self._pending = self._pending[:size], self._pending[size:]
        return chunk

    def close(self):
        self.closed = True


def script_info(**overrides):
    info = {
        "name": "AbletonMCP_JJ",
        "script_version": EXPECTED_REMOTE_SCRIPT_VERSION,
        "protocol_version": 1,
        "port": 9878,
        "capabilities": ["get_script_info", "get_session_info"],
        "snapshot_schema": "ableton_mcp_snapshot_v2",
    }
    info.update(overrides)
    return json.dumps({"status": "success", "result": info}).encode("utf-8")


def opener_for(sock, seen=None):
    def opener(host, port, timeout):
        if seen is not None:
            seen.append((host, port, timeout))
        return sock
    return opener


def test_healthy_script_is_ok():
    sock = FakeSocket([script_info()])
    seen = []
    report = doctor.run_doctor("127.0.0.1", 45678, timeout=1.5, opener=opener_for(sock, seen))
    assert report["ok"] is True
    assert seen == [("127.0.0.1", 45678, 1.5)]
    assert sock.sent == [{"type": "get_script_info", "params": {}}]
    assert sock.closed
    assert set(report["checks"]) == {"bundle", "port", "handshake", "identity", "version"}
    assert all(check["ok"] for check in report["checks"].values())
    assert report["script"]["name"] == "AbletonMCP_JJ"
    assert report["script"]["script_version"] == EXPECTED_REMOTE_SCRIPT_VERSION
    assert report["expected_script_version"] == EXPECTED_REMOTE_SCRIPT_VERSION
    assert report["bundled_script_version"] == EXPECTED_REMOTE_SCRIPT_VERSION
    assert report["server_version"] == "1.5.0+jj.1"
    assert report["hints"] == []
    json.dumps(report)  # serialisable as printed


def test_defaults_come_from_server_config(monkeypatch):
    import MCP_Server.server as server
    monkeypatch.setattr(server, "ABLETON_HOST", "localhost")
    monkeypatch.setattr(server, "ABLETON_PORT", 9878)
    seen = []
    doctor.run_doctor(opener=opener_for(FakeSocket([script_info()]), seen))
    assert seen[0][:2] == ("localhost", 9878)


def test_nothing_listening():
    def refuse(host, port, timeout):
        raise ConnectionRefusedError("[WinError 10061] refused")
    report = doctor.run_doctor("127.0.0.1", 45679, opener=refuse)
    assert report["ok"] is False
    assert report["checks"]["port"]["ok"] is False
    assert "ConnectionRefusedError" in report["checks"]["port"]["error"]
    assert "handshake" not in report["checks"]
    assert any("AbletonMCP_JJ" in hint for hint in report["hints"])


def test_version_mismatch_is_reported():
    sock = FakeSocket([script_info(script_version="1.8.0")])
    report = doctor.run_doctor("127.0.0.1", 45680, opener=opener_for(sock))
    assert report["ok"] is False
    assert report["checks"]["version"] == {
        "ok": False, "script": "1.8.0", "expected": EXPECTED_REMOTE_SCRIPT_VERSION}
    assert report["checks"]["identity"]["ok"] is True
    assert any("ableton-mcp-jj-install" in hint for hint in report["hints"])


def test_stock_script_on_the_port_fails_identity():
    sock = FakeSocket([script_info(name="AbletonMCP", port=9877)])
    report = doctor.run_doctor("127.0.0.1", 9877, opener=opener_for(sock))
    assert report["ok"] is False
    assert report["checks"]["identity"] == {
        "ok": False, "name": "AbletonMCP", "expected": "AbletonMCP_JJ"}


def test_script_without_handshake_command():
    reply = json.dumps({"status": "error", "message": "Unknown command: get_script_info"}).encode()
    report = doctor.run_doctor("127.0.0.1", 45681, opener=opener_for(FakeSocket([reply])))
    assert report["ok"] is False
    assert report["checks"]["handshake"]["ok"] is False
    assert report["script"]["script_version"] == "legacy"
    assert report["checks"]["identity"]["skipped"]
    assert any("another Remote Script" in hint for hint in report["hints"])


@pytest.mark.parametrize("reply", [socket.timeout("timed out"), b"", b"not json"])
def test_handshake_failures(reply):
    sock = FakeSocket([reply])
    report = doctor.run_doctor("127.0.0.1", 45682, timeout=0.2, opener=opener_for(sock))
    assert report["ok"] is False
    assert report["checks"]["port"]["ok"] is True
    assert report["checks"]["handshake"]["ok"] is False
    assert report["checks"]["handshake"]["error"]
    assert sock.closed


def test_bundle_version_drift_fails(monkeypatch):
    monkeypatch.setattr(doctor, "_bundled_script_version", lambda: "0.0.1")
    report = doctor.run_doctor("127.0.0.1", 45683, opener=opener_for(FakeSocket([script_info()])))
    assert report["ok"] is False
    assert report["checks"]["bundle"]["ok"] is False


def test_cli_prints_json_and_sets_exit_code(capsys):
    code = doctor.main(["--host", "127.0.0.1", "--port", "45684", "--timeout", "0.5"],
                       opener=opener_for(FakeSocket([script_info()])))
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["ok"] is True and report["port"] == 45684

    def refuse(host, port, timeout):
        raise ConnectionRefusedError("refused")
    code = doctor.main(["--port", "45685"], opener=refuse)
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["ok"] is False
