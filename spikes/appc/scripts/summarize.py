"""Resumo de um ou mais dumps do host ctypes; compara IDs entre execucoes.

Uso: python summarize.py <dump1.json> [dump2.json]
"""
import collections
import json
import re
import sys

d1 = json.load(open(sys.argv[1], encoding="utf-8"))
c = d1["class"]
print(f"{c['name']} | cid={c['cid']} | sub={c['subCategories']} | sdk={c['sdkVersion']} "
      f"| v={c['version']} | ctrl={d1.get('controller_cid')}")
print("host_log:", collections.Counter(d1["host_log"]).most_common(5))
ps = d1["params"]
flags = collections.Counter(tuple(p["flagNames"]) for p in ps)
print("total:", len(ps), "| flags:", flags.most_common(6))
midi = [p for p in ps if re.match(r"(MIDI CC|VST3_|VST_ProgramChange|MIDI CC helper)", p["title"])]
auto = [p for p in ps if "kCanAutomate" in p["flagNames"]]
print("automatizaveis:", len(auto), "| tipo MIDI-CC/helper:", len(midi))
real = [p for p in auto if p not in midi]
print("exemplos (automatizaveis, sem MIDI CC):")
for p in real[:15]:
    print(f"   id={p['id']:<11} {p['title']!r:40} short={p['shortTitle']!r} units={p['units']!r} "
          f"steps={p['stepCount']}")
if len(real) > 15:
    print(f"   ... +{len(real) - 15}; ultimos:",
          [(p["id"], p["title"]) for p in real[-5:]])
if len(ps) <= 5:
    for p in ps:
        print("   ", p)
if len(sys.argv) > 2:
    d2 = json.load(open(sys.argv[2], encoding="utf-8"))
    a = [(p["id"], p["title"]) for p in ps]
    b = [(p["id"], p["title"]) for p in d2["params"]]
    print("run2 identico (id+titulo, mesma ordem):", a == b,
          "| mesmo conjunto:", set(a) == set(b), "| n2:", len(b))
