"""Carrega um VST3 com pedalboard e despeja tudo o que der sobre os parametros.

Uso: python probe_pedalboard.py <caminho.vst3> <saida.json> [plugin_name]
"""
import json
import sys
import time

import pedalboard

path = sys.argv[1]
out = sys.argv[2]
name = sys.argv[3] if len(sys.argv) > 3 else None

t0 = time.time()
names = []
try:
    names = pedalboard.VST3Plugin.get_plugin_names_for_file(path)
except Exception as e:  # noqa: BLE001
    names = [f"ERR {e!r}"]
print("plugin names in file:", names, flush=True)

p = pedalboard.load_plugin(path, plugin_name=name) if name else pedalboard.load_plugin(path)
t1 = time.time()
print("loaded in %.1fs" % (t1 - t0), flush=True)
print("plugin dir:", [a for a in dir(p) if not a.startswith("__")], flush=True)

res = {"path": path, "names_in_file": names, "load_s": round(t1 - t0, 2)}
for attr in ("name", "descriptive_name", "manufacturer_name", "category", "identifier",
             "version", "is_instrument", "is_effect", "has_shared_container"):
    try:
        v = getattr(p, attr)
        res[attr] = v if isinstance(v, (str, int, float, bool, type(None))) else repr(v)
    except Exception as e:  # noqa: BLE001
        res[attr] = f"ERR {e!r}"

raw = p._parameters
print("n raw params:", len(raw), flush=True)
if raw:
    print("raw param dir:", [a for a in dir(raw[0]) if not a.startswith("__")], flush=True)
params = []
for i, rp in enumerate(raw):
    d = {"index": i}
    for a in dir(rp):
        if a.startswith("_"):
            continue
        try:
            v = getattr(rp, a)
        except Exception as e:  # noqa: BLE001
            d[a] = f"ERR {e!r}"
            continue
        if callable(v):
            continue
        d[a] = v if isinstance(v, (str, int, float, bool, type(None))) else repr(v)
    params.append(d)
res["params"] = params
res["python_param_keys"] = list(p.parameters.keys())
with open(out, "w", encoding="utf-8") as f:
    json.dump(res, f, ensure_ascii=False, indent=1)
print("wrote", out, flush=True)
