"""Leitura (mode=ro) do Live-plugins-1.db: esquema e linhas dos plugins-alvo.

Uso: python live_db_peek.py [termo ...]
"""
import sqlite3
import sys

DB = "file:C:/Users/jerso/AppData/Local/Ableton/Live Database/Live-plugins-1.db?mode=ro"
con = sqlite3.connect(DB, uri=True)
tables = con.execute("select name, sql from sqlite_master where type='table'").fetchall()
for name, sql in tables:
    print("TABLE", name, "|", (sql or "").replace("\n", " ")[:400])
terms = sys.argv[1:] or ["STRINGS", "TONEX", "Gojira", "AmpliTube 5", "EZdrummer 3"]
for name, _ in tables:
    cols = [r[1] for r in con.execute(f"pragma table_info('{name}')")]
    for row in con.execute(f"select * from '{name}'"):
        txt = " ".join(str(x) for x in row if not isinstance(x, bytes))
        if any(t in txt for t in terms):
            print(name, {c: (v if not isinstance(v, bytes) else f"<{len(v)}b>")
                         for c, v in zip(cols, row)})
