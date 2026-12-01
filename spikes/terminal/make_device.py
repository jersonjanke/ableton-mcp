"""Build the spike Max for Live audio effect "Terminal Spike.amxd".

The device passes audio through untouched (plugin~ -> plugout~) and shows:
  * two jweb views in the device panel (offscreen and onscreen rendering);
  * two buttons that open the same page in a floating Max window
    (offscreen / onscreen), so the keyboard can be compared in each place;
  * a "Recarregar" button that reloads every view (new single-use token).

Usage:
  python -I spikes/terminal/make_device.py            # writes build/Terminal Spike.amxd
  python -I spikes/terminal/make_device.py --install  # also copies it to the User Library

.amxd layout (same as Max's own fourin_fourout.amxd example):
  b"ampf" u32(4) b"aaaa" | b"meta" u32(4) u32(0) | b"ptch" u32(n) <patcher JSON>\n\0
"""
from __future__ import annotations

import argparse
import json
import shutil
import struct
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = 9879
BASE = f"http://127.0.0.1:{PORT}/?mode=echo&label="
APPVERSION = {"major": 9, "minor": 0, "revision": 7, "architecture": "x64", "modernui": 1}
USER_LIBRARY_DIR = Path.home() / "Documents" / "Ableton" / "User Library" / "Spike Terminal"
DEVICE_HEIGHT = 169
WINDOW = (980, 600)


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

    def obj(self, text: str, rect, ins: int = 1, outs: int = 1, **attrs) -> str:
        return self.add("newobj", rect, text=text, ins=ins, outs=outs, **attrs)

    def msg(self, text: str, rect) -> str:
        return self.add("message", rect, text=text, ins=2, outs=1)

    def comment(self, text: str, rect, present=None) -> str:
        attrs = {"presentation": 1, "presentation_rect": [float(v) for v in present]} if present else {}
        return self.add("comment", rect, text=text, ins=1, outs=0, **attrs)

    def connect(self, src: str, outlet: int, dst: str, inlet: int) -> None:
        self.lines.append({"patchline": {"source": [src, outlet], "destination": [dst, inlet]}})

    def patcher(self, rect, **extra) -> dict:
        p = {"fileversion": 1, "appversion": APPVERSION, "classnamespace": "box",
             "rect": [float(v) for v in rect], "default_fontsize": 10.0, "default_fontface": 0,
             "default_fontname": "Arial Bold", "gridsize": [8.0, 8.0], "boxes": self.boxes, "lines": self.lines}
        p.update(extra)
        return p


def jweb(p: Patch, rect, present, label: str, rendermode: int) -> str:
    # rendermode enum (Max 9 jweb.maxref): 0 Offscreen, 1 Onscreen, 2 Offscreen transparent.
    return p.add("jweb", rect, ins=1, outs=1, url=BASE + label, rendermode=rendermode, disablefind=1,
                 presentation=1, presentation_rect=[float(v) for v in present])


def live_text(p: Patch, rect, present, text: str, longname: str, varname: str) -> str:
    return p.add("live.text", rect, text=text, texton=text, ins=1, outs=2, mode=0, parameter_enable=1,
                 varname=varname, presentation=1, presentation_rect=[float(v) for v in present],
                 saved_attribute_attributes={"valueof": {
                     "parameter_enum": ["val1", "val2"], "parameter_longname": longname,
                     "parameter_mmax": 1, "parameter_modmode": 0, "parameter_shortname": text[:15],
                     "parameter_type": 2, "parameter_invisible": 0}})


def window_subpatcher(label: str, rendermode: int) -> dict:
    """Floating window: inlet 0 is driven by pcontrol, inlet 1 sets the float flag."""
    w, h = WINDOW
    p = Patch()
    p.add("inlet", [20, 20, 30, 30], ins=0, outs=1, comment="pcontrol")
    flags_in = p.add("inlet", [80, 20, 30, 30], ins=0, outs=1, comment="flags")
    trig = p.obj("t b", [80, 60, 30, 22], ins=1, outs=1, outtype=["bang"])
    flags = p.msg("window flags float, window exec, front", [80, 90, 220, 22])
    this = p.obj("thispatcher", [80, 120, 70, 22], ins=1, outs=2)
    reload_r = p.obj(f"r ---reload_{label}", [320, 20, 140, 22], ins=1, outs=1)
    view = jweb(p, [320, 60, 320, 200], [0, 0, w, h], label, rendermode)
    p.connect(flags_in, 0, trig, 0)
    p.connect(trig, 0, flags, 0)
    p.connect(flags, 0, this, 0)
    p.connect(reload_r, 0, view, 0)
    return p.patcher([120, 120, w, h], openinpresentation=1, title=f"Terminal spike ({label})",
                     toolbarvisible=0, statusbarvisible=0, enablehscroll=0, enablevscroll=0)


def build() -> dict:
    p = Patch()
    # Audio passes straight through.
    a_in = p.obj("plugin~", [20, 20, 60, 22], ins=2, outs=2, outtype=["signal", "signal"])
    a_out = p.obj("plugout~", [20, 380, 60, 22], ins=2, outs=2, outtype=["signal", "signal"])
    p.connect(a_in, 0, a_out, 0)
    p.connect(a_in, 1, a_out, 1)

    p.comment("Terminal spike: painel offscreen", [120, 20, 200, 18], present=[4, 0, 300, 16])
    p.comment("painel onscreen", [440, 20, 200, 18], present=[388, 0, 300, 16])
    panel_off = jweb(p, [120, 40, 300, 120], [4, 16, 380, 150], "painel-offscreen", 0)
    panel_on = jweb(p, [440, 40, 300, 120], [388, 16, 380, 150], "painel-onscreen", 1)

    x = 774
    reload_btn = live_text(p, [120, 200, 100, 20], [x, 16, 130, 20], "Recarregar", "Recarregar", "recarregar")
    reload_t = p.obj("t b", [120, 230, 30, 22], outs=1, outtype=["bang"])
    p.connect(reload_btn, 0, reload_t, 0)
    targets = [("painel-offscreen", panel_off), ("painel-onscreen", panel_on)]
    for i, (label, view) in enumerate(targets):
        m = p.msg(f"url {BASE}{label}", [120 + i * 330, 260, 320, 22])
        p.connect(reload_t, 0, m, 0)
        p.connect(m, 0, view, 0)

    for i, (label, rendermode, title) in enumerate([("janela-offscreen", 0, "Janela offscreen"),
                                                     ("janela-onscreen", 1, "Janela onscreen")]):
        y = 300 + i * 0
        bx = 120 + i * 330
        btn = live_text(p, [bx, y, 100, 20], [x, 42 + i * 26, 130, 20], title, title, label)
        trig = p.obj("t b b", [bx, y + 30, 40, 22], outs=2, outtype=["bang", "bang"])
        open_m = p.msg("open", [bx + 60, y + 60, 40, 22])
        pctl = p.obj("pcontrol", [bx + 60, y + 90, 60, 22])
        sub = p.obj(f"p {label}", [bx, y + 130, 120, 22], ins=2, outs=0, patcher=window_subpatcher(label, rendermode))
        reload_m = p.msg(f"url {BASE}{label}", [bx + 140, y + 90, 180, 22])
        reload_s = p.obj(f"s ---reload_{label}", [bx + 140, y + 120, 150, 22], ins=1, outs=0)
        p.connect(btn, 0, trig, 0)
        p.connect(trig, 1, open_m, 0)
        p.connect(open_m, 0, pctl, 0)
        p.connect(pctl, 0, sub, 0)
        p.connect(trig, 0, sub, 1)
        p.connect(reload_t, 0, reload_m, 0)
        p.connect(reload_m, 0, reload_s, 0)

    p.comment(f"servidor 127.0.0.1:{PORT}\nuv run spikes/terminal/server.py", [120, 480, 240, 40],
              present=[x, 98, 134, 60])

    patcher = p.patcher([40, 80, 900, 560], openinpresentation=1, openrect=[0.0, 0.0, 0.0, float(DEVICE_HEIGHT)],
                        devicewidth=910.0, title="Terminal Spike", description="Spike: terminal (xterm.js) no Live",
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
    path.write_bytes(head + b"ptch" + struct.pack("<I", len(body)) + body)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=HERE / "build" / "Terminal Spike.amxd")
    parser.add_argument("--install", action="store_true", help=f"copy to {USER_LIBRARY_DIR}")
    args = parser.parse_args()
    write_amxd(args.out, build())
    print(f"escrito {args.out} ({args.out.stat().st_size} bytes)")
    if args.install:
        USER_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
        dest = USER_LIBRARY_DIR / args.out.name
        shutil.copy2(args.out, dest)
        print(f"instalado em {dest}")


if __name__ == "__main__":
    main()
