"""Spike helper: log every change of Live state that a stray key press could cause.

Polls the fork's Remote Script (127.0.0.1:9878, read-only commands) and appends one
JSON line per change, so the key log of the page can be matched with what Live did:
  Space -> is_playing, Tab -> focused_document_view, arrows -> selected track/scene,
  Ctrl+Z -> can_undo/can_redo, letters -> draw mode, metronome, record...

Usage:  python -I spikes/terminal/watch_live.py [--out file.jsonl] [--seconds N]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import time
from pathlib import Path

HOST, PORT = "127.0.0.1", 9878


class Live:
    def __init__(self) -> None:
        self.sock = socket.create_connection((HOST, PORT), timeout=5)

    def call(self, kind: str, params: dict | None = None) -> dict:
        self.sock.sendall(json.dumps({"type": kind, "params": params or {}}).encode())
        buf = b""
        while True:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("Live closed the socket")
            buf += chunk
            try:
                reply = json.loads(buf.decode("utf-8"))
                break
            except ValueError:
                continue
        if reply.get("status") == "error":
            raise RuntimeError(reply.get("message"))
        return reply.get("result", {})


def snapshot(live: Live) -> dict:
    state: dict = {}
    t = live.call("get_transport")
    for key in ("is_playing", "metronome", "loop", "tempo", "overdub", "arrangement_overdub"):
        state[key] = t.get(key)
    state["song_time"] = round(t.get("current_song_time") or 0.0, 2)
    state.update({f"undo.{k}": v for k, v in live.call("get_undo_state").items() if k != "unavailable"})
    for path in ("application.view", "song.view"):
        probe = live.call("lom_probe", {"path": path, "include_values": True, "max_items": 200})
        for name, value in (probe.get("values") or {}).items():
            state[f"{path}.{name}"] = value
        for name, value in (probe.get("objects") or {}).items():
            state[f"{path}.{name}"] = value
    return state


def main() -> None:
    default = Path(os.environ.get("LOCALAPPDATA", ".")) / "ableton-mcp-jj" / "terminal-spike" / "live-state.jsonl"
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=default)
    parser.add_argument("--seconds", type=float, default=1800)
    parser.add_argument("--interval", type=float, default=0.15)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    live = Live()
    before = snapshot(live)
    with args.out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": round(time.time(), 3), "ev": "baseline", "state": before}, ensure_ascii=False) + "\n")
        print("baseline:", json.dumps(before, ensure_ascii=False)[:600], flush=True)
        end = time.time() + args.seconds
        while time.time() < end:
            time.sleep(args.interval)
            now = snapshot(live)
            changed = {k: [before.get(k), v] for k, v in now.items() if before.get(k) != v}
            if now.get("is_playing") and before.get("is_playing"):
                changed.pop("song_time", None)  # moves on its own while playing
            if changed:
                line = {"ts": round(time.time(), 3), "ev": "change", "changed": changed}
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
                fh.flush()
                print(time.strftime("%H:%M:%S"), json.dumps(changed, ensure_ascii=False)[:400], flush=True)
            before = now


if __name__ == "__main__":
    main()
