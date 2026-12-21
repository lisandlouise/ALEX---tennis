#!/usr/bin/env python3
"""Prova dei due avvisi del prematch ("apertura con valore" e "under totale game") con una partita inventata:
manda i due messaggi Telegram veri (con la scritta PROVA) e non scrive niente nel repository.
Lanciare con il workflow "Esegui script". Si cancella da solo alla fine."""
import datetime
import json
import pathlib
import subprocess
import tempfile

import prematch as P

P.DIR = pathlib.Path(tempfile.mkdtemp())
orig = P.telegram
P.telegram = lambda text: orig("🧪 PROVA – partita inventata, ignorare\n\n" + text)
now = P.now()
day = now.strftime("%Y-%m-%d")
d = {"id": "PROVA1", "inizio": (now + datetime.timedelta(hours=1)).isoformat(), "g1": "Rossi M.", "g2": "Bianchi L.",
     "torneo": "ATP - SINGOLARE: Torneo di prova", "te_id": "T1", "invertiti": 0, "pin_id": "9"}
partite = {"diretta": {"PROVA1": d}, "te": {"T1": {"id": "T1"}}}
stato = {"diretta": {}, "te": {"T1": {"sig": {}, "pin": [1.40, 3.10, now.isoformat()]}},
         "pinnacle": {"sig": {}, "cnt": {}, "tot": {"9": [[[21.5, 1.95, 1.90, 500.0], [22.5, 1.80, 2.05, 500.0]], now.isoformat()]}}}
st = stato["diretta"].setdefault("PROVA1", {"sig": {}, "n": 1})
comp = {"GoldBet": {"vincente|match||1": 1.52, "vincente|match||2": 2.45, "totale_game|match|21.5|2": 2.05},
        "Lottomatica": {"vincente|match||1": 1.52, "vincente|match||2": 2.45},
        "Sisal": {"vincente|match||1": 1.42, "vincente|match||2": 2.75, "totale_game|match|21.5|2": 1.88}}
P.opening_check("PROVA1", d, st, comp, partite, stato, day)
P.under_check("PROVA1", d, st, comp, stato, day)
for f in ("giocate_aperture.jsonl", "giocate_under.jsonl"):
    p = P.DIR / f
    print(f, p.read_text(encoding="utf-8") if p.exists() else "NON SCRITTO")
subprocess.run(["git", "rm", "-q", "-f", "prova_avvisi.py"])
