"""Spike helper: for each key sent by keytest.py, show what the page saw and what Live did.

Usage: python -I report.py --label painel-offscreen --live-state <live-state.jsonl> [--since TS]
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

BASE = Path(os.environ.get("LOCALAPPDATA", ".")) / "ableton-mcp-jj" / "terminal-spike"


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--live-state", type=Path, required=True)
    parser.add_argument("--since", type=float, default=0.0)
    parser.add_argument("--window", type=float, default=0.85)
    args = parser.parse_args()

    sent = [e for e in read(BASE / "sent.jsonl") if e["label"] == args.label and e["ts"] >= args.since]
    starts = [e for e in sent if e["ev"] == "start"]
    if not starts:
        raise SystemExit("nenhum envio com esse rótulo")
    t0 = starts[-1]["ts"]
    sent = [e for e in sent if e["ts"] >= t0 and e["ev"] == "sent"]
    page = [e for e in read(BASE / "keylog.jsonl") if e["ts"] >= t0 - 0.2]
    live = [e for e in read(args.live_state) if e.get("ev") == "change" and e["ts"] >= t0 - 0.2]

    print(f"{'enviado':<14} {'página (' + args.label + ')':<34} {'outra página':<18} {'eco':<26} Live")
    for i, s in enumerate(sent):
        lo = s["ts"] - 0.05
        hi = sent[i + 1]["ts"] - 0.05 if i + 1 < len(sent) else s["ts"] + args.window
        mine = [e for e in page if lo <= e["ts"] < hi and e["label"] == args.label]
        other = [e for e in page if lo <= e["ts"] < hi and e["label"] != args.label and e.get("ev") == "key"]
        keys = [("C+" if e.get("ctrl") else "") + ("S+" if e.get("shift") else "") + (e.get("key") or "")
                for e in mine if e.get("ev") == "key"]
        extra = [e["ev"] + ("" if e.get("ok") is None else (":ok" if e.get("ok") else ":erro"))
                 for e in mine if e.get("ev") not in ("key", "input")]
        echo = [e.get("repr", "") for e in mine if e.get("ev") == "input"]
        changes = {}
        for e in live:
            if lo <= e["ts"] < hi + 0.3:
                for k, (a, b) in e["changed"].items():
                    if k in ("song_time",):
                        continue
                    changes[k.split(".")[-1]] = f"{a}->{b}"
        print(f"{s['key']:<14} {' '.join(keys + extra)[:34]:<34} {' '.join(o['label'] for o in other)[:18]:<18} "
              f"{' '.join(echo)[:26]:<26} {'; '.join(f'{k}: {v}' for k, v in changes.items())[:120]}")


if __name__ == "__main__":
    main()
