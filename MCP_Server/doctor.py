"""``ableton-mcp-jj doctor``: check that this fork's Remote Script answers.

Prints one JSON object to stdout, ``{"ok": ..., ...}``, and exits 0 when every
check passes, 1 otherwise. It opens one TCP connection to the configured
host/port, sends the read-only ``get_script_info`` command and closes the
connection. It never changes Live and never installs anything.

Checks:
- ``port``: something accepts connections on host:port;
- ``handshake``: it answers ``get_script_info`` like a versioned AbletonMCP script;
- ``identity``: the script is this fork's (``name == "AbletonMCP_JJ"``), not the
  stock AbletonMCP script that normally sits on 9877;
- ``version``: the loaded script version matches what this server expects;
- ``bundle``: the script shipped with this package has that same version
  (offline check, no Live needed).
"""

from __future__ import annotations

import argparse
import json
import re
import socket
from typing import Any, Callable

DEFAULT_TIMEOUT = 5.0

Opener = Callable[[str, int, float], Any]


def open_socket(host: str, port: int, timeout: float) -> socket.socket:
    """IPv4 TCP connection, like AbletonConnection (the script binds 127.0.0.1)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
    except Exception:
        sock.close()
        raise
    return sock


def _bundled_script_version() -> str | None:
    from .remote_script_install import bundled_remote_script_init

    try:
        text = bundled_remote_script_init().read_text(encoding="utf-8")
    except Exception:
        return None
    match = re.search(r'^SCRIPT_VERSION = "([^"]+)"', text, flags=re.M)
    return match.group(1) if match else None


def _command_sender(sock, timeout: float) -> Callable[..., dict]:
    """send_command-compatible callable over an already connected socket."""
    from .server import AbletonCommandError, AbletonConnection

    framing = AbletonConnection(host="", port=0)

    def send(command_type: str, params: dict | None = None) -> dict:
        sock.settimeout(timeout)
        sock.sendall(json.dumps({"type": command_type, "params": params or {}}).encode("utf-8"))
        response = json.loads(framing.receive_full_response(sock).decode("utf-8"))
        if not isinstance(response, dict):
            raise ValueError("Unexpected response: " + repr(response)[:200])
        if response.get("status") == "error":
            raise AbletonCommandError(
                response.get("message", "Unknown error from Ableton"), response.get("error")
            )
        return response.get("result", {})

    return send


def run_doctor(
    host: str | None = None,
    port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    opener: Opener = open_socket,
) -> dict[str, Any]:
    """Run every check and return the report (``report["ok"]`` is the verdict)."""
    from . import __version__
    from .remote_script_install import (
        EXPECTED_REMOTE_SCRIPT_VERSION,
        REMOTE_SCRIPT_FOLDER_NAME,
    )
    from .script_handshake import handshake
    from .server import ABLETON_HOST, ABLETON_PORT

    host = host or ABLETON_HOST
    port = ABLETON_PORT if port is None else int(port)
    bundled = _bundled_script_version()
    checks: dict[str, dict[str, Any]] = {}
    hints: list[str] = []
    report: dict[str, Any] = {
        "ok": False,
        "host": host,
        "port": port,
        "server_version": __version__,
        "expected_control_surface": REMOTE_SCRIPT_FOLDER_NAME,
        "expected_script_version": EXPECTED_REMOTE_SCRIPT_VERSION,
        "bundled_script_version": bundled,
        "script": None,
        "checks": checks,
        "hints": hints,
    }

    checks["bundle"] = {
        "ok": bundled == EXPECTED_REMOTE_SCRIPT_VERSION,
        "bundled": bundled,
        "expected": EXPECTED_REMOTE_SCRIPT_VERSION,
    }
    if not checks["bundle"]["ok"]:
        hints.append(
            "The packaged Remote Script does not match the server's expected version: "
            "run `python tools/sync_remote_script.py` and reinstall the package."
        )

    try:
        sock = opener(host, port, timeout)
    except Exception as error:
        checks["port"] = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        hints.append(
            f"Nothing answered on {host}:{port}. Open Live and select "
            f"{REMOTE_SCRIPT_FOLDER_NAME} in a free Control Surface slot "
            "(Settings > Link, Tempo & MIDI). Run `ableton-mcp-jj-install` first if "
            "it is not in the list. If port.txt sets another port, set ABLETON_PORT "
            "to match."
        )
        return report
    checks["port"] = {"ok": True}

    try:
        info = handshake(_command_sender(sock, timeout))
    finally:
        try:
            sock.close()
        except Exception:
            pass

    script_version = info.get("script_version")
    report["script"] = {
        "name": info.get("name"),
        "script_version": script_version,
        "protocol_version": info.get("protocol_version"),
        "port": info.get("port"),
        "capability_count": len(info.get("capabilities") or []),
    }

    handshake_ok = not info.get("error") and script_version not in (None, "legacy")
    checks["handshake"] = {"ok": handshake_ok, "error": info.get("error")}
    if not handshake_ok:
        if script_version == "legacy":
            hints.append(
                f"{host}:{port} answered but does not know get_script_info: it is probably "
                "another Remote Script (the stock AbletonMCP uses 9877). Check ABLETON_PORT."
            )
        else:
            hints.append(
                "The handshake failed. If it timed out, a dialog may be open in Live "
                "(it blocks Remote Scripts until dismissed)."
            )
        for name in ("identity", "version"):
            checks[name] = {"ok": False, "skipped": "handshake failed"}
        return report

    name = info.get("name")
    checks["identity"] = {
        "ok": name == REMOTE_SCRIPT_FOLDER_NAME,
        "name": name,
        "expected": REMOTE_SCRIPT_FOLDER_NAME,
    }
    if not checks["identity"]["ok"]:
        hints.append(
            f"{host}:{port} is served by a script named {name!r}, not "
            f"{REMOTE_SCRIPT_FOLDER_NAME}. Point ABLETON_PORT at this fork's port (9878 "
            "unless port.txt says otherwise)."
        )

    checks["version"] = {
        "ok": script_version == EXPECTED_REMOTE_SCRIPT_VERSION,
        "script": script_version,
        "expected": EXPECTED_REMOTE_SCRIPT_VERSION,
    }
    if not checks["version"]["ok"]:
        hints.append(
            f"Loaded Remote Script is v{script_version}, this server expects "
            f"v{EXPECTED_REMOTE_SCRIPT_VERSION}: run `ableton-mcp-jj-install`, then "
            "restart Live (or re-select the Control Surface)."
        )

    report["ok"] = all(check.get("ok") for check in checks.values())
    return report


def main(argv: list[str] | None = None, opener: Opener = open_socket) -> int:
    parser = argparse.ArgumentParser(
        prog="ableton-mcp-jj doctor",
        description="Check the connection to the AbletonMCP_JJ Remote Script and print JSON.",
    )
    parser.add_argument("--host", default=None, help="Default: ABLETON_HOST or localhost")
    parser.add_argument("--port", type=int, default=None, help="Default: ABLETON_PORT or 9878")
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT,
        help=f"Seconds for connect and handshake (default {DEFAULT_TIMEOUT:g})",
    )
    args = parser.parse_args(argv)

    report = run_doctor(args.host, args.port, args.timeout, opener=opener)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1
