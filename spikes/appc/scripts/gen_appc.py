"""Gera um Default.appc a partir do dump do host ctypes (SO dentro do scratchpad).

Uso:
  python gen_appc.py <dump.json> <saida.appc> --ids 1,2,3          (ParamIDs, na ordem)
  python gen_appc.py <dump.json> <saida.appc> --first N            (N primeiros automatizaveis)
  python gen_appc.py <dump.json> <saida.appc> --like <Default.appc> (mesmos ids de outro .appc)
Layout igual ao do Live: 4 linhas por coluna (y-slot 0..3), colunas em x-slot.
"""
import json
import re
import sys
from urllib.parse import quote

dump = json.load(open(sys.argv[1], encoding="utf-8"))
out = sys.argv[2]
mode, arg = sys.argv[3], sys.argv[4]
by_id = {p["id"]: p for p in dump["params"]}

if mode == "--ids":
    ids = [int(x) for x in arg.split(",")]
elif mode == "--like":
    ref = json.load(open(arg, encoding="utf-8"))
    ids = [p["id"] for g in ref["groups"] for p in g["parameters"]]
else:
    skip = re.compile(r"^(MIDI CC|VST3_|VST_ProgramChange)")
    ids = [p["id"] for p in dump["params"]
           if "kCanAutomate" in p["flagNames"] and "kIsBypass" not in p["flagNames"]
           and not skip.match(p["title"])][: int(arg)]

missing = [i for i in ids if i not in by_id]
if missing:
    raise SystemExit(f"ParamIDs inexistentes no plugin: {missing}")

cls = dump["class"]
kind = "instr" if "Instrument" in cls["subCategories"] else "audiofx"
doc = {
    "id": "application/vnd.ableton.plugin-configuration",
    "version": "1.0",
    "device-id": f"device:vst3:{kind}:{cls['cid']}?n={quote(cls['name'])}",
    "mpe-enabled": False,
    "mpe-settings": {"zone-type": 0, "first-note-channel": 1, "last-note-channel": 15},
    "groups": [{"name": "Default", "parameters": [
        {"name": by_id[i]["title"], "id": i, "x-slot": n // 4, "y-slot": n % 4}
        for n, i in enumerate(ids)]}],
}
with open(out, "w", encoding="utf-8", newline="\n") as f:
    f.write(json.dumps(doc, indent=4, ensure_ascii=False))
print("escrito", out, "com", len(ids), "parametros")
