"""Keep the bundled Remote Script identical to the canonical one (dev tool).

The Remote Script is edited in ``AbletonMCP_Remote_Script/__init__.py``. The
installer ships ``MCP_Server/bundled_ableton_remote_script/AbletonMCP_init.py``,
so after every edit run:

    python tools/sync_remote_script.py           # copy canonical -> bundled
    python tools/sync_remote_script.py --check   # exit 1 if the copies differ

The copy is byte-for-byte (line endings included). Nothing outside the
repository is touched.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE = REPO_ROOT / "AbletonMCP_Remote_Script" / "__init__.py"
BUNDLED = REPO_ROOT / "MCP_Server" / "bundled_ableton_remote_script" / "AbletonMCP_init.py"


def in_sync(source: Path | None = None, bundled: Path | None = None) -> bool:
    """True when the bundled copy exists and matches the source byte for byte."""
    source = SOURCE if source is None else source
    bundled = BUNDLED if bundled is None else bundled
    return bundled.is_file() and source.read_bytes() == bundled.read_bytes()


def sync(source: Path | None = None, bundled: Path | None = None) -> bool:
    """Copy source over bundled. Returns True if the bundled file changed."""
    source = SOURCE if source is None else source
    bundled = BUNDLED if bundled is None else bundled
    if not source.is_file():
        raise FileNotFoundError(f"Remote Script source not found: {source}")
    if in_sync(source, bundled):
        return False
    bundled.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, bundled)
    if not in_sync(source, bundled):
        raise OSError(f"verification failed: {bundled} does not match {source}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="Only compare the two copies; exit 1 if they differ",
    )
    args = parser.parse_args(argv)

    if args.check:
        if in_sync():
            print(f"OK: {BUNDLED.relative_to(REPO_ROOT)} matches {SOURCE.relative_to(REPO_ROOT)}")
            return 0
        print(
            f"OUT OF SYNC: {BUNDLED.relative_to(REPO_ROOT)} differs from "
            f"{SOURCE.relative_to(REPO_ROOT)}. Run: python tools/sync_remote_script.py",
            file=sys.stderr,
        )
        return 1

    changed = sync()
    state = "updated" if changed else "already up to date"
    print(f"{BUNDLED.relative_to(REPO_ROOT)} {state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
