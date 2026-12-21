#!/usr/bin/env python3
"""Correzione una tantum della colonna `qualificazione` (era 1 anche per partite di tabellone nei mesi
ricostruiti dai CSV). Regola: diretta -> 1 solo se il nome del torneo contiene "Qualificazion";
TennisExplorer -> stesso valore della partita diretta collegata, altrimenti dal turno TE.
Si cancella da solo alla fine. Lanciare con il workflow "Esegui script"."""
import csv
import gzip
import io
import pathlib
import subprocess


def rw(path, fix):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return 0, 0
    cols = list(rows[0].keys())
    changed = 0
    for r in rows:
        new = fix(r)
        if str(r.get("qualificazione", "")) != str(new):
            changed += 1
        r["qualificazione"] = new
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        f.write(buf.getvalue())
    return len(rows), changed


tot = [0, 0, 0]
for di in sorted(pathlib.Path("data/diretta").glob("*/matches.csv.gz")):
    mese = di.parent.name
    te_q = {}

    def fix_di(r):
        q = int("qualific" in (r.get("torneo") or "").lower())
        if r.get("te_id"):
            te_q[r["te_id"]] = q
        return q
    n, c = rw(di, fix_di)
    tot[0] += n
    tot[1] += c
    te = pathlib.Path("data/te") / mese / "matches.csv.gz"
    if te.exists():
        n2, c2 = rw(te, lambda r: te_q.get(r["id"], int("qualif" in (r.get("turno") or "").lower())))
        tot[2] += c2
    print(mese, "diretta", n, "corrette", c)
print("Totale diretta %d, corrette %d; TE corrette %d" % tuple(tot))
subprocess.run(["git", "add", "data"])
subprocess.run(["git", "rm", "-q", "correggi_qualificazione.py"])
