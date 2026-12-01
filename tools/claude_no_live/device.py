"""Builds "Claude no Live.amxd", the Max for Live side of Claude no Live.

Audio effect that passes audio through untouched (plugin~ -> plugout~). Put it on the Main track.

  panel     status line (jweb "status" view: its connection tells the companion that this set has
            the device), "Abrir terminal" and "Reconectar" buttons.
  window    floating Max window titled "Claude no Live" (a window of Live itself) with the session
            (jweb "terminal" view, onscreen rendering: in the spike every key stayed in the page).
            Opens by itself when the device loads. The companion docks it and sends the new size,
            which comes back from the page as "termsize w h" and resizes the jweb.

Everything is event driven (loadbang, deferlow, websockets): with Live's audio engine off, timed
objects may not run. The maxurl presence ping (metro) is only a second signal.

The secret is read at load time from a file in the user's profile ([text] read); the URLs are
built with sprintf, so the .amxd itself holds no secret.

.amxd layout (same as Max's own fourin_fourout.amxd example):
  b"ampf" u32(4) b"aaaa" | b"meta" u32(4) u32(0) | b"ptch" u32(n) <patcher JSON>\\n\\0
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

APP = "Claude no Live"
APPVERSION = {"major": 9, "minor": 0, "revision": 7, "architecture": "x64", "modernui": 1}
DEVICE_HEIGHT = 169
WINDOW_RECT = [100, 80, 520, 880]   # logical units; the companion moves/resizes it afterwards


class Patch:
    def __init__(self) -> None:
        self.boxes: list[dict] = []
        self.lines: list[dict] = []
        self._n = 0

    def add(self, maxclass: str, rect, *, text: str | None = None, ins: int = 1, outs: int = 0,
            outtype=None, **attrs) -> str:
        self._n += 1
        box_id = f"obj-{self._n}"
        box = {"id": box_id, "maxclass": maxclass, "numinlets": ins, "numoutlets": outs,
               "patching_rect": [float(v) for v in rect]}
        if outs:
            box["outlettype"] = list(outtype) if outtype else [""] * outs
        if text is not None:
            box["text"] = text
        box.update(attrs)
        self.boxes.append({"box": box})
        return box_id

    def obj(self, text: str, rect, ins: int = 1, outs: int = 1, outtype=None, **attrs) -> str:
        return self.add("newobj", rect, text=text, ins=ins, outs=outs, outtype=outtype, **attrs)

    def msg(self, text: str, rect) -> str:
        return self.add("message", rect, text=text, ins=2, outs=1)

    def comment(self, text: str, rect, present=None, **attrs) -> str:
        if present:
            attrs.update(presentation=1, presentation_rect=[float(v) for v in present])
        return self.add("comment", rect, text=text, ins=1, outs=0, **attrs)

    def connect(self, src: str, outlet: int, dst: str, inlet: int = 0) -> None:
        self.lines.append({"patchline": {"source": [src, outlet], "destination": [dst, inlet]}})

    def patcher(self, rect, **extra) -> dict:
        p = {"fileversion": 1, "appversion": APPVERSION, "classnamespace": "box",
             "rect": [float(v) for v in rect], "default_fontsize": 10.0, "default_fontface": 0,
             "default_fontname": "Arial Bold", "gridsize": [8.0, 8.0], "boxes": self.boxes, "lines": self.lines}
        p.update(extra)
        return p


def live_text(p: Patch, rect, present, text: str, varname: str, mode: int = 0) -> str:
    """mode 0 = button (bang), 1 = toggle (1/0)."""
    return p.add("live.text", rect, text=text, texton=text, ins=1, outs=2, mode=mode, parameter_enable=1,
                 varname=varname, presentation=1, presentation_rect=[float(v) for v in present],
                 saved_attribute_attributes={"valueof": {
                     "parameter_enum": ["val1", "val2"], "parameter_longname": text, "parameter_mmax": 1,
                     "parameter_modmode": 0, "parameter_shortname": text[:15], "parameter_type": 2,
                     # 2 = hidden: not stored in the set, no automation, no undo step.
                     "parameter_invisible": 2}})


def window_patcher() -> dict:
    x, y, w, h = WINDOW_RECT
    p = Patch()
    p.add("inlet", [20, 20, 30, 30], ins=0, outs=1, comment="pcontrol")
    r_float = p.obj("r ---float", [80, 20, 80, 22])
    # No title bar and no resize border: it sits on the Lessons panel like a panel of Live.
    flags = p.msg("window notitle, window flags float, window flags nogrow, window flags nozoom, "
                  "window flags nominimize, window exec", [80, 50, 200, 22])
    this = p.obj("thispatcher", [80, 80, 70, 22], ins=1, outs=2)
    r_url = p.obj("r ---termurl", [300, 20, 90, 22])
    # rendermode (Max 9 jweb.maxref): 0 offscreen, 1 onscreen, 2 offscreen transparent.
    view = p.add("jweb", [300, 60, 200, 200], ins=1, outs=1, url="", rendermode=1, disablefind=1,
                 presentation=1, presentation_rect=[0.0, 0.0, float(w), float(h)])
    route = p.obj("route termsize", [300, 280, 90, 22], ins=2, outs=2)
    resize = p.obj("prepend presentation_rect 0 0", [300, 310, 170, 22], ins=2, outs=1)
    # After "close" + "open" the jweb is recreated and ignores the same URL: go through
    # about:blank first so it always navigates (trigger fires right to left).
    t_url = p.obj("t l b", [400, 20, 40, 22], outs=2, outtype=["", "bang"])
    blank = p.msg("url about:blank", [450, 50, 100, 22])
    p.connect(r_float, 0, flags)
    p.connect(flags, 0, this)
    p.connect(r_url, 0, t_url)
    p.connect(t_url, 1, blank)
    p.connect(blank, 0, view)
    p.connect(t_url, 0, view)
    p.connect(view, 0, route)
    p.connect(route, 0, resize)
    p.connect(resize, 0, view)
    return p.patcher([x, y, w, h], openinpresentation=1, title=APP, toolbarvisible=0, statusbarvisible=0,
                     enablehscroll=0, enablevscroll=0, bgcolor=[0.118, 0.118, 0.118, 1.0])


def build(secret_file: Path, port: int) -> dict:
    secret = Path(secret_file).as_posix()
    if " " in secret:
        raise ValueError("o caminho do segredo não pode ter espaços (o Max divide a mensagem neles)")
    base = f"http://127.0.0.1:{int(port)}"
    p = Patch()

    a_in = p.obj("plugin~", [20, 20, 60, 22], ins=2, outs=2, outtype=["signal", "signal"])
    a_out = p.obj("plugout~", [20, 600, 60, 22], ins=2, outs=2, outtype=["signal", "signal"])
    p.connect(a_in, 0, a_out, 0)
    p.connect(a_in, 1, a_out, 1)

    # ---- panel
    p.comment(APP, [120, 20, 120, 18], present=[6, 2, 220, 18], fontsize=12.0)
    status = p.add("jweb", [120, 40, 220, 60], ins=1, outs=1, url="", rendermode=0, disablefind=1,
                   presentation=1, presentation_rect=[4.0, 22.0, 224.0, 48.0])
    open_btn = live_text(p, [360, 40, 100, 20], [4, 76, 110, 22], "Terminal", "terminal", mode=1)
    recon_btn = live_text(p, [480, 40, 100, 20], [118, 76, 110, 22], "Reconectar", "reconectar")
    p.comment("Fica no painel Lessons (Help). Fechar: X da Ajuda ou Ctrl+Alt+C. Sets sem este device: "
              "Windows Terminal, mesma sessão.", [600, 40, 220, 40], present=[4, 104, 224, 56], linecount=3)

    # ---- secret -> URLs (on load and on "Reconectar")
    load = p.obj("loadbang", [20, 120, 60, 22], ins=1, outs=1, outtype=["bang"])
    t_load = p.obj("t b b", [20, 150, 40, 22], outs=2, outtype=["bang", "bang"])
    s_read = p.obj("s ---readsecret", [80, 180, 100, 22], ins=1, outs=0)
    defer_open = p.obj("deferlow", [20, 180, 55, 22])
    s_open = p.obj("s ---open", [20, 210, 70, 22], ins=1, outs=0)
    p.connect(load, 0, t_load)
    p.connect(t_load, 1, s_read)
    p.connect(t_load, 0, defer_open)
    p.connect(defer_open, 0, s_open)

    r_read = p.obj("r ---readsecret", [200, 120, 100, 22])
    read_msg = p.msg(f"read {secret}", [200, 150, 380, 22])
    text = p.obj("text", [200, 180, 50, 22], ins=1, outs=3, outtype=["", "bang", "int"])
    line0 = p.msg("line 0", [260, 210, 45, 22])
    route_set = p.obj("route set", [200, 240, 60, 22], ins=2, outs=2)
    as_symbol = p.obj("prepend symbol", [200, 270, 90, 22], ins=2, outs=1)
    t_sec = p.obj("t b s s s", [200, 300, 80, 22], outs=4, outtype=["bang", "", "", ""])
    p.connect(r_read, 0, read_msg)
    p.connect(read_msg, 0, text)
    p.connect(text, 1, line0)
    p.connect(line0, 0, text)
    p.connect(text, 0, route_set)
    p.connect(route_set, 0, as_symbol)
    p.connect(as_symbol, 0, t_sec)

    sp_status = p.obj(f"sprintf url {base}/?k=%s&view=status", [200, 340, 330, 22])
    p.connect(t_sec, 3, sp_status)
    p.connect(sp_status, 0, status)

    sp_term = p.obj(f"sprintf url {base}/?k=%s&view=terminal", [200, 370, 340, 22])
    set_term = p.obj("prepend set", [200, 400, 75, 22], ins=2, outs=1)
    term_url = p.msg("", [200, 430, 300, 22])
    s_url = p.obj("s ---termurl", [200, 460, 85, 22], ins=1, outs=0)
    p.connect(t_sec, 2, sp_term)
    p.connect(sp_term, 0, set_term)
    p.connect(set_term, 0, term_url)
    p.connect(term_url, 0, s_url)

    sp_ping = p.obj(f"sprintf get {base}/presence?k=%s", [560, 340, 300, 22])
    set_ping = p.obj("prepend set", [560, 370, 75, 22], ins=2, outs=1)
    ping = p.msg("", [560, 430, 300, 22])
    start = p.msg("1", [720, 370, 25, 22])
    metro = p.obj("metro 2000", [720, 400, 70, 22], ins=2, outs=1, outtype=["bang"])
    maxurl = p.obj("maxurl", [560, 460, 55, 22], ins=1, outs=2)
    p.connect(t_sec, 1, sp_ping)
    p.connect(sp_ping, 0, set_ping)
    p.connect(set_ping, 0, ping)
    p.connect(t_sec, 0, start)
    p.connect(start, 0, metro)
    p.connect(metro, 0, ping)
    p.connect(ping, 0, maxurl)

    # ---- open the floating window (on load, and from the button)
    r_open = p.obj("r ---open", [20, 260, 70, 22])
    t_open = p.obj("t b b b", [20, 290, 50, 22], outs=3, outtype=["bang", "bang", "bang"])
    open_msg = p.msg("open", [90, 320, 40, 22])
    pctl = p.obj("pcontrol", [90, 350, 60, 22])
    window = p.obj("p claude-window", [20, 390, 110, 22], ins=1, outs=0, patcher=window_patcher())
    defer_url = p.obj("deferlow", [55, 320, 55, 22])
    s_float = p.obj("s ---float", [20, 320, 65, 22], ins=1, outs=0)
    # "Terminal" toggle (the window has no title bar, so no X of its own). Off must NOT close the
    # window: pcontrol "close" destroys the jweb's browser and it comes back black. The status page
    # tells the companion instead ("terminal 0/1" -> window.max.bindInlet), and it hides/shows it.
    sel = p.obj("sel 1 0", [160, 260, 55, 22], ins=1, outs=3)
    vis_on = p.msg("terminal 1", [220, 290, 65, 22])
    vis_off = p.msg("terminal 0", [220, 320, 65, 22])
    show_on = p.msg("set 1", [160, 230, 40, 22])
    p.connect(open_btn, 0, sel)
    p.connect(sel, 0, t_open)
    p.connect(sel, 0, vis_on)
    p.connect(sel, 1, vis_off)
    p.connect(vis_on, 0, status)
    p.connect(vis_off, 0, status)
    # ...and the other way: Ctrl+Alt+C or closing Help change the state; only update the display.
    route_state = p.obj("route terminalstate", [360, 110, 110, 22], ins=2, outs=2)
    set_state = p.obj("prepend set", [360, 140, 75, 22], ins=2, outs=1)
    p.connect(status, 0, route_state)
    p.connect(route_state, 0, set_state)
    p.connect(set_state, 0, open_btn)
    p.connect(r_open, 0, t_open)
    p.connect(r_open, 0, show_on)
    p.connect(show_on, 0, open_btn)
    p.connect(t_open, 2, open_msg)
    p.connect(open_msg, 0, pctl)
    p.connect(pctl, 0, window)
    p.connect(t_open, 1, defer_url)
    p.connect(defer_url, 0, term_url)
    p.connect(t_open, 0, s_float)

    # ---- reconnect: read the secret again and reload the terminal page
    t_recon = p.obj("t b b", [480, 80, 40, 22], outs=2, outtype=["bang", "bang"])
    s_read2 = p.obj("s ---readsecret", [520, 110, 100, 22], ins=1, outs=0)
    defer_recon = p.obj("deferlow", [480, 110, 55, 22])
    p.connect(recon_btn, 0, t_recon)
    p.connect(t_recon, 1, s_read2)
    p.connect(t_recon, 0, defer_recon)
    p.connect(defer_recon, 0, term_url)

    patcher = p.patcher([40, 80, 900, 640], openinpresentation=1,
                        openrect=[0.0, 0.0, 0.0, float(DEVICE_HEIGHT)], devicewidth=232.0, title=APP,
                        description="Sessão global do Claude Code dentro do Live",
                        project={"version": 1, "amxdtype": 1633771873, "readonly": 0, "devpathtype": 0,
                                 "devpath": ".", "sortmode": 0, "autoorganize": 1, "hideprojectwindow": 1,
                                 "showdependencies": 1, "autolocalize": 0, "contents": {"patchers": {}},
                                 "layout": {}, "searchpath": {}, "detailsvisible": 0},
                        autosave=0)
    return {"patcher": patcher}


def write_amxd(path: Path, doc: dict) -> None:
    body = json.dumps(doc, indent="\t", ensure_ascii=False).encode("utf-8") + b"\n\x00"
    head = b"ampf" + struct.pack("<I", 4) + b"aaaa" + b"meta" + struct.pack("<I", 4) + struct.pack("<I", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".amxd.tmp")
    tmp.write_bytes(head + b"ptch" + struct.pack("<I", len(body)) + body)
    tmp.replace(path)


def read_amxd(path: Path) -> dict:
    data = path.read_bytes()
    start = data.index(b"ptch")
    size = struct.unpack("<I", data[start + 4:start + 8])[0]
    return json.loads(data[start + 8:start + 8 + size].rstrip(b"\x00"))
