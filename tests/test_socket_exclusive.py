"""The Remote Script must not share its port with another listener on Windows."""
import re
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "AbletonMCP_Remote_Script" / "__init__.py").read_text(encoding="utf-8")


def test_windows_uses_exclusive_address_use():
    start = SOURCE.index("def start_server(self):")
    body = SOURCE[start:SOURCE.index("self.server.bind(", start)]
    assert 'hasattr(socket, "SO_EXCLUSIVEADDRUSE")' in body
    assert "socket.SO_EXCLUSIVEADDRUSE, 1" in body
    # SO_REUSEADDR is only the non-Windows fallback.
    assert re.search(r"else:\s+self\.server\.setsockopt\(socket\.SOL_SOCKET, socket\.SO_REUSEADDR, 1\)", body)
