# /// script
# requires-python = "==3.12.*"
# dependencies = ["aiohttp==3.14.5", "pywinpty==3.1.2"]
# ///
"""Spike: terminal inside Live (Max for Live jweb + xterm.js + ConPTY).

Throwaway code to answer three questions before building the real feature:
  1. Do keys typed in a jweb stay in the page, or do they also reach Live
     (Space = play/stop, Tab = Session/Arrangement, Ctrl+Z = undo...)?
  2. Does a floating Max window behave better than the device panel?
  3. Does the Claude Code TUI render correctly in xterm.js inside jweb?

Run:  uv run spikes/terminal/server.py   (from the repo root)

Security (a shell over a websocket is a remote shell for any web page that can
reach it, so these checks are not optional even in a spike):
  * binds 127.0.0.1 only; Host header must be 127.0.0.1/localhost:PORT
    (blocks DNS rebinding);
  * the page is only served to top-level navigations (Sec-Fetch-Site none or
    same-origin, Sec-Fetch-Dest document), never framed (CSP frame-ancestors);
  * each page load gets a single-use token that expires in 60 s; the websocket
    needs that token AND an Origin equal to this server;
  * the client picks a mode from a fixed list, never a command line.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

from aiohttp import WSMsgType, web

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
PORT = 9879
TOKEN_TTL = 60.0
MODES = ("echo", "shell", "claude")

# Variables that belong to the Claude Code session that started this server.
# A shell or a new `claude` opened in the terminal must not inherit them (one
# of them is a messaging token).
SESSION_ENV = {
    "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_BRIDGE_SESSION_ID",
    "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_MESSAGING_TOKEN",
}

CONTROL_NAMES = {
    "\x03": "Ctrl+C", "\x16": "Ctrl+V", "\x1a": "Ctrl+Z", "\x0c": "Ctrl+L", "\x04": "Ctrl+D",
    "\t": "Tab", "\r": "Enter", "\x7f": "Backspace", "\x08": "Ctrl+Backspace", "\x1b": "Esc",
    " ": "Espaço", "\x1b[A": "Seta cima", "\x1b[B": "Seta baixo", "\x1b[C": "Seta direita",
    "\x1b[D": "Seta esquerda", "\x1b[Z": "Shift+Tab",
}


def allowed_hosts(port: int) -> set[str]:
    return {f"127.0.0.1:{port}", f"localhost:{port}"}


def allowed_origins(port: int) -> set[str]:
    return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}


def is_top_level_navigation(headers) -> bool:
    site = headers.get("Sec-Fetch-Site")
    dest = headers.get("Sec-Fetch-Dest")
    if site is not None and site not in ("none", "same-origin"):
        return False
    if dest is not None and dest != "document":
        return False
    return True


def child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV}
    env.setdefault("COLORTERM", "truecolor")
    return env


def is_elevated() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 - non-Windows or no shell32
        return False


def mode_argv(mode: str) -> list[str]:
    if mode == "shell":
        return ["powershell.exe", "-NoLogo"]
    if mode == "claude":
        exe = shutil.which("claude")
        if exe is None:
            raise RuntimeError("claude não está no PATH")
        return [exe]
    raise ValueError(mode)


def describe_input(data: str) -> str:
    if data in CONTROL_NAMES:
        name = CONTROL_NAMES[data]
    elif len(data) == 1 and data.isprintable():
        name = "tecla"
    elif len(data) > 1 and all(c.isprintable() for c in data):
        name = f"texto ({len(data)} caracteres, provavelmente colado)"
    else:
        name = "sequência"
    return f"\x1b[36mrecebido\x1b[0m {data!r:<14} \x1b[33m{name}\x1b[0m\r\n"


class Server:
    def __init__(self, port: int, log_path: Path, cwd: Path):
        self.port = port
        self.log_path = log_path
        self.cwd = cwd
        self.tokens: dict[str, tuple[str, str, float]] = {}
        self.log_lock = threading.Lock()
        log_path.parent.mkdir(parents=True, exist_ok=True)

    # ---------- log ----------
    def log(self, label: str, mode: str, event: dict) -> None:
        line = {"ts": round(time.time(), 3), "label": label, "mode": mode, **event}
        with self.log_lock, self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        kind = event.get("ev")
        if kind == "key":
            mods = "+".join(m for m in ("ctrl", "alt", "shift", "meta") if event.get(m))
            print(f"[{label}] tecla {event.get('key')!r} {event.get('code')} {mods}", flush=True)
        elif kind != "input":
            print(f"[{label}] {kind} {json.dumps({k: v for k, v in event.items() if k != 'ev'}, ensure_ascii=False)}", flush=True)

    # ---------- guards ----------
    def check_host(self, request: web.Request) -> None:
        if request.headers.get("Host") not in allowed_hosts(self.port):
            raise web.HTTPForbidden(text="host")

    def issue_token(self, mode: str, label: str) -> str:
        now = time.monotonic()
        for tok, (_, _, exp) in list(self.tokens.items()):
            if exp < now:
                del self.tokens[tok]
        token = secrets.token_urlsafe(24)
        self.tokens[token] = (mode, label, now + TOKEN_TTL)
        return token

    def take_token(self, token: str | None) -> tuple[str, str] | None:
        if not token:
            return None
        entry = self.tokens.pop(token, None)
        if entry is None or entry[2] < time.monotonic():
            return None
        return entry[0], entry[1]

    # ---------- handlers ----------
    async def page(self, request: web.Request) -> web.Response:
        self.check_host(request)
        if not is_top_level_navigation(request.headers):
            raise web.HTTPForbidden(text="navigation")
        mode = request.query.get("mode", "echo")
        if mode not in MODES:
            raise web.HTTPBadRequest(text="mode")
        label = "".join(c for c in request.query.get("label", "sem-nome") if c.isalnum() or c in "-_")[:40]
        cfg = {"token": self.issue_token(mode, label), "mode": mode, "label": label, "modes": MODES}
        cfg_json = json.dumps(cfg).replace("<", "\\u003c")
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__CFG__", cfg_json)
        self.log(label, mode, {"ev": "page", "ua": request.headers.get("User-Agent", "")[:200],
                               "sec_fetch_site": request.headers.get("Sec-Fetch-Site")})
        return web.Response(text=html, content_type="text/html", headers={
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                f"connect-src ws://127.0.0.1:{self.port} ws://localhost:{self.port}; "
                "font-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
                "form-action 'none'"),
            "X-Frame-Options": "DENY",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        })

    async def static(self, request: web.Request) -> web.StreamResponse:
        self.check_host(request)
        name = request.match_info["name"]
        if name not in {"xterm.js", "xterm.css", "addon-fit.js", "app.js"}:
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC / name, headers={"Cache-Control": "no-store"})

    async def ws(self, request: web.Request) -> web.WebSocketResponse:
        self.check_host(request)
        if request.headers.get("Origin") not in allowed_origins(self.port):
            raise web.HTTPForbidden(text="origin")
        granted = self.take_token(request.query.get("t"))
        if granted is None:
            raise web.HTTPForbidden(text="token")
        mode, label = granted
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 20)
        await ws.prepare(request)
        self.log(label, mode, {"ev": "ws-open"})
        try:
            if mode == "echo":
                await self.run_echo(ws, label)
            else:
                await self.run_pty(ws, label, mode)
        finally:
            self.log(label, mode, {"ev": "ws-close"})
        return ws

    async def client_messages(self, ws: web.WebSocketResponse, label: str, mode: str):
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            kind = data.get("t")
            if kind in ("k", "e"):
                ev = data.get("ev") if isinstance(data.get("ev"), dict) else {}
                ev = {k: v for k, v in ev.items() if isinstance(v, (str, int, float, bool)) or v is None}
                self.log(label, mode, {"ev": "key" if kind == "k" else ev.pop("type", "event"), **ev})
            else:
                yield data

    async def run_echo(self, ws: web.WebSocketResponse, label: str) -> None:
        await ws.send_str("\x1b[1mModo eco\x1b[0m: cada tecla que chegar aqui aparece abaixo. "
                          "Nada é executado.\r\n\r\n")
        async for data in self.client_messages(ws, label, "echo"):
            if data.get("t") == "i" and isinstance(data.get("d"), str):
                self.log(label, "echo", {"ev": "input", "repr": repr(data["d"])[:80]})
                await ws.send_str(describe_input(data["d"]))

    async def run_pty(self, ws: web.WebSocketResponse, label: str, mode: str) -> None:
        from winpty import PtyProcess

        loop = asyncio.get_running_loop()
        try:
            proc = PtyProcess.spawn(mode_argv(mode), cwd=str(self.cwd), env=child_env(), dimensions=(30, 100))
        except Exception as error:  # noqa: BLE001 - spike: show the reason in the terminal
            await ws.send_str(f"\r\nFalha ao abrir {mode}: {error}\r\n")
            return
        self.log(label, mode, {"ev": "pty-start", "pid": proc.pid})

        def pump() -> None:
            while True:
                try:
                    chunk = proc.read(8192)
                except EOFError:
                    break
                except Exception:  # noqa: BLE001
                    break
                if chunk:
                    asyncio.run_coroutine_threadsafe(ws.send_str(chunk), loop)
            asyncio.run_coroutine_threadsafe(ws.close(), loop)

        threading.Thread(target=pump, name=f"pty-{label}", daemon=True).start()
        try:
            async for data in self.client_messages(ws, label, mode):
                kind = data.get("t")
                if kind == "i" and isinstance(data.get("d"), str):
                    proc.write(data["d"])
                elif kind == "r":
                    cols, rows = data.get("c"), data.get("r")
                    if isinstance(cols, int) and isinstance(rows, int) and 2 <= cols <= 500 and 2 <= rows <= 300:
                        proc.setwinsize(rows, cols)
        finally:
            if proc.isalive():
                try:
                    proc.terminate(force=True)
                except Exception:  # noqa: BLE001
                    pass
            self.log(label, mode, {"ev": "pty-end"})

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.page)
        app.router.add_get("/static/{name}", self.static)
        app.router.add_get("/ws", self.ws)
        return app


def main() -> None:
    default_log = Path(os.environ.get("LOCALAPPDATA", ".")) / "ableton-mcp-jj" / "terminal-spike" / "keylog.jsonl"
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--log", type=Path, default=default_log)
    parser.add_argument("--cwd", type=Path, default=Path.home() / "projetos" / "ableton-mcp",
                        help="pasta onde o shell/claude abre (o repo, para o AbletonMCP-dev aparecer)")
    parser.add_argument("--allow-admin", action="store_true", help="aceitar rodar elevado (não use)")
    args = parser.parse_args()
    if is_elevated() and not args.allow_admin:
        # Any local process can ask this server for a shell, so an elevated server would hand
        # an administrator shell to unelevated programs.
        print("Recusado: este processo está como Administrador. Inicie o servidor sem elevação "
              "(ex.: iniciar-servidor.cmd aberto pelo Explorer).", file=sys.stderr, flush=True)
        return 2
    server = Server(args.port, args.log, args.cwd)
    print(f"Terminal spike em http://127.0.0.1:{args.port}/  log: {args.log}", flush=True)
    web.run_app(server.app(), host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    sys.exit(main())
