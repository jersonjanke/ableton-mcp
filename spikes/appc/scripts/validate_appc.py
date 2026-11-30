"""Compara um .appc existente (so leitura) com o dump do host ctypes.

Uso: python validate_appc.py <Default.appc> <dump.json>
"""
import json
import sys
from urllib.parse import quote

appc = json.load(open(sys.argv[1], encoding="utf-8"))
dump = json.load(open(sys.argv[2], encoding="utf-8"))
by_id = {p["id"]: p for p in dump["params"]}

cls = dump["class"]
kind = "instr" if "Instrument" in cls["subCategories"] else "audiofx"
dev = f"device:vst3:{kind}:{cls['cid']}?n={quote(cls['name'])}"
print("device-id appc :", appc["device-id"])
print("device-id gerado:", dev, "->", "OK" if dev == appc["device-id"] else "DIFERENTE")

ok = bad = 0
for g in appc["groups"]:
    for p in g["parameters"]:
        q = by_id.get(p["id"])
        title = q["title"] if q else None
        match = title == p["name"]
        ok += match
        bad += not match
        if not match:
            print(f"  X id={p['id']} appc={p['name']!r} plugin={title!r}")
print(f"parametros: {ok} batem, {bad} nao batem (de {ok + bad})")
