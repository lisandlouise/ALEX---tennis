#!/usr/bin/env python3
"""Rilevazione prematch con orario (H4): quote dei book italiani (diretta.it) e internazionali/sharp (TennisExplorer:
Pinnacle, Betfair, bet365, ...), dall'apertura fino all'inizio della partita.

Resta attivo per MAX_MINUTI (default 340) e ogni 5 minuti controlla quali partite vanno fotografate:
  piu' di 6 ore all'inizio  -> ogni 60 minuti
  da 6 a 2 ore              -> ogni 30 minuti
  ultime 2 ore              -> ogni 10 minuti
Si salvano solo le quote CAMBIATE rispetto alla fotografia precedente (piu' l'orario di ogni controllo in stato.json).
Elenco partite aggiornato ogni 60 minuti (oggi + 2 giorni), sia da diretta.it sia da TennisExplorer.

Uscita (una cartella per giorno UTC):
  data/prematch/AAAA-MM-GG/diretta.jsonl.gz  {t, id, b: {bookmaker: {"mercato|periodo|linea|lato": quota}}}
  data/prematch/AAAA-MM-GG/te.jsonl.gz       {t, id, b: {bookmaker: {"mercato|periodo|linea|lato": [quota, orario_ultimo_cambio]}}}
  data/prematch/partite.json                  partite seguite (giocatori, inizio, torneo, id dell'altra fonte)
  data/prematch/stato.json                    ultime firme e orari dei controlli
  data/prematch/registro.txt                  ultime righe del registro
Opzioni: FILTRO=tutti (anche Challenger/ITF, per provare fuori stagione), PROVA=1 (un solo giro).
Salva nel repository ogni 30 minuti (git). Non si ferma per un errore. Richiede mese.py nella stessa cartella.
"""
import datetime
import gzip
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import traceback

import mese

UTC = datetime.timezone.utc
MAX_MIN = float(os.environ.get("MAX_MINUTI", "340"))
PROVA = os.environ.get("PROVA") == "1"
TUTTI = os.environ.get("FILTRO") == "tutti"
DIR = pathlib.Path("data/prematch")
T0 = time.time()
LOG = []
ORIZZONTE_H = 40          # si seguono le partite che iniziano entro 40 ore
PIN_KEY = os.environ.get("PINNAPI_KEY", "").strip()
PIN_CAP = int(os.environ.get("PINNAPI_CAP", "24"))     # richieste al giorno per il tennis (il piano gratuito ne ha 100 in tutto, NBA compresa)
PIN_OGNI_MIN = int(os.environ.get("PINNAPI_OGNI_MIN", "60"))
mese.PAUSE = float(os.environ.get("PAUSA", "0.8"))


def now():
    return datetime.datetime.now(UTC)


def log(m):
    line = "[%s] %s" % (now().strftime("%Y-%m-%d %H:%M:%S"), m)
    print(line, flush=True)
    LOG.append(line)
    del LOG[:-400]


def load(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def dump(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, p)


def append(day, name, obj):
    p = DIR / day / (name + ".jsonl.gz")
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p, "at", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


# ------------------------------------------------------------- elenco partite
def main_slugs():
    """Slug TennisExplorer dei tornei ATP/WTA principali (da tournaments.csv, tutti gli anni)."""
    import csv
    p = pathlib.Path("data/reference/tournaments.csv")
    out = set()
    if p.exists():
        for r in csv.DictReader(open(p, encoding="utf-8")):
            if r["livello"] in mese.MAIN_LV:
                out.add(r["slug_te"])
    return out


def te_upcoming(tour, day, slugs):
    url = "%s/matches/?type=%s-single&year=%d&month=%d&day=%d" % (mese.TE, tour, day.year, day.month, day.day)
    st, html = mese.http_get(url)
    if st != 200:
        return st, []
    out, cur, seen = [], None, set()
    for m in re.finditer(r'href="(/([a-z0-9-]+)/(\d{4})/(?:atp|wta)-(?:men|women)/)"|href="/match-detail/\?id=(\d+)"', html):
        if m.group(1):
            cur = (m.group(2), int(m.group(3)))
        elif m.group(4) and m.group(4) not in seen and cur:
            seen.add(m.group(4))
            ok = TUTTI or cur[0] in slugs
            if ok and not any(w in cur[0] for w in ("doubles", "utr", "exhibition")):
                out.append({"id": m.group(4), "slug_te": cur[0], "anno": cur[1], "circuito": tour.upper()})
    return st, out


def di_upcoming():
    """Partite in programma da diretta.it (feed del giorno, oggi e i 2 giorni dopo)."""
    out = []
    for d in (0, 1, 2):
        st, txt = mese.http_get("%s/x/feed/f_2_%d_1_it_1" % (mese.DI, d), mese.feed_headers())
        mese.pause()
        if st != 200:
            log("diretta feed giorno +%d: HTTP %s" % (d, st))
            continue
        for r in mese.parse_feed(txt):
            stage = (r.get("_stage") or "").upper()
            main = (stage.startswith("ATP - SINGOLARE") or stage.startswith("WTA - SINGOLARE")) \
                and not any(w in stage for w in ("NEXT GEN", "UNITED CUP", "DAVIS", "BILLIE", "LAVER", "HOPMAN", "ESIBIZ"))
            if not (main or (TUTTI and "SINGOLARE" in stage)):
                continue
            try:
                t = datetime.datetime.fromtimestamp(int(r.get("AD")), UTC)
            except Exception:
                continue
            out.append({"id": r["AA"], "inizio": t.isoformat(), "stato": r.get("AB"), "torneo": r.get("_stage"),
                        "g1": r.get("AE", ""), "g2": r.get("AF", ""), "hp": r.get("JA"), "ap": r.get("JB"),
                        "qualificazione": int("QUALIFIC" in stage)})
    return out


def refresh(partite):
    slugs = main_slugs()
    n_te = n_di = 0
    for d in di_upcoming():
        old = partite["diretta"].get(d["id"], {})
        old.update(d)
        partite["diretta"][d["id"]] = old
        n_di += 1
    for off in (0, 1, 2):
        day = (now() + datetime.timedelta(days=off)).date()
        for tour in ("atp", "wta"):
            st, ms = te_upcoming(tour, day, slugs)
            mese.pause()
            if st != 200:
                log("TE %s %s: HTTP %s" % (tour, day, st))
            for m in ms:
                partite["te"].setdefault(m["id"], {}).update(m)
                n_te += 1
    # collegamento TE <-> diretta con i nomi (quando TE ha gia' i nomi, dalla prima fotografia)
    for tid, t in partite["te"].items():
        if t.get("diretta_id") or not t.get("g1"):
            continue
        tdt = datetime.datetime.fromisoformat(t["inizio_utc"]) if t.get("inizio_utc") else None
        for did, d in partite["diretta"].items():
            if d.get("te_id"):
                continue
            ddt = datetime.datetime.fromisoformat(d["inizio"])
            if tdt and abs((ddt - tdt).total_seconds()) > 36 * 3600:
                continue
            a = mese.same_player(d["g1"], t["g1"]) and mese.same_player(d["g2"], t["g2"])
            b = mese.same_player(d["g1"], t["g2"]) and mese.same_player(d["g2"], t["g1"])
            if a or b:
                t["diretta_id"], d["te_id"], d["invertiti"] = did, tid, int(b and not a)
                break
    # pulizia: partite iniziate da piu' di 2 giorni
    lim = (now() - datetime.timedelta(days=2)).isoformat()
    partite["diretta"] = {k: v for k, v in partite["diretta"].items() if v.get("inizio", "9") >= lim}
    partite["te"] = {k: v for k, v in partite["te"].items() if (v.get("inizio_utc") or "9") >= lim}
    log("Elenco: diretta %d, TE %d (in seguimento: diretta %d, TE %d)" % (n_di, n_te, len(partite["diretta"]), len(partite["te"])))


# ------------------------------------------------------------- fotografie
def interval_min(start_iso, te=False):
    h = (datetime.datetime.fromisoformat(start_iso) - now()).total_seconds() / 3600
    if h < 0 or h > ORIZZONTE_H:
        return None
    if te:   # TennisExplorer: meno richieste (la pagina dice gia' l'orario dell'ultimo cambio), per non farsi bloccare
        return 20 if h <= 2 else 60 if h <= 6 else 120
    return 10 if h <= 2 else 30 if h <= 6 else 60


def due(stato, key, start_iso, te=False):
    iv = interval_min(start_iso, te) if start_iso else 120
    if iv is None:
        return False
    last = stato.get(key, {}).get("t")
    return not last or (now() - datetime.datetime.fromisoformat(last)).total_seconds() >= iv * 60 - 30


def compact_di(rows):
    out = {}
    for o in rows:
        k = "%s|%s|%s|%s" % (o["mercato"], o["periodo"], o["linea"], o["lato"])
        out.setdefault(o["bookmaker"], {})[k] = o["chiusura"]
    return out


def compact_te(rows):
    out = {}
    for o in rows:
        k = "%s|%s|%s|%s" % (o["mercato"], o["periodo"], o["linea"], o["lato"])
        out.setdefault(o["bookmaker"], {})[k] = [o["chiusura"], o["chiusura_utc"]]
    return out


def changed(prev_sig, cur):
    """Solo i bookmaker con quote cambiate; aggiorna le firme."""
    out = {}
    for b, v in cur.items():
        s = json.dumps(v, sort_keys=True)
        if prev_sig.get(b) != s:
            out[b] = v
            prev_sig[b] = s
    return out


def snapshot_round(partite, stato):
    t = now()
    day = t.strftime("%Y-%m-%d")
    n_di = n_te = n_rows = 0
    for did, d in sorted(partite["diretta"].items(), key=lambda kv: kv[1].get("inizio", "")):
        if d.get("stato") not in (None, "1") or not due(stato["diretta"], did, d.get("inizio")):
            continue
        kind, rows = mese.di_odds(did, d.get("hp"), d.get("ap"))
        mese.pause()
        st = stato["diretta"].setdefault(did, {"sig": {}})
        st["t"] = now().isoformat()
        st["n"] = st.get("n", 0) + 1
        if kind != "ok":
            continue
        ch = changed(st["sig"], compact_di(rows))
        if ch:
            append(day, "diretta", {"t": st["t"], "id": did, "b": ch})
            n_rows += 1
        st.setdefault("primo", st["t"])
        n_di += 1
        if not time_left(5):
            break
    for tid, m in sorted(partite["te"].items(), key=lambda kv: kv[1].get("inizio_utc") or ""):
        if not due(stato["te"], tid, m.get("inizio_utc") or (now() + datetime.timedelta(hours=12)).isoformat(), te=True):
            continue
        try:
            r = mese.te_match(tid, m)
        except Exception as e:
            log("TE %s: %s" % (tid, e))
            continue
        time.sleep(2.0)
        st = stato["te"].setdefault(tid, {"sig": {}})
        st["t"] = now().isoformat()
        if "errore" in r:
            log("TE %s: %s" % (tid, r["errore"]))
            continue
        for k in ("inizio_utc", "g1", "g2", "g1_te", "g2_te", "turno"):
            if r.get(k):
                m[k] = r[k]
        if m.get("inizio_utc") and datetime.datetime.fromisoformat(m["inizio_utc"]) <= now():
            continue
        ch = changed(st["sig"], compact_te([o for o in r["odds"] if not o["dopo_inizio"]]))
        if ch:
            append(day, "te", {"t": st["t"], "id": tid, "b": ch})
            n_rows += 1
        n_te += 1
        if not time_left(5):
            break
    if n_di or n_te:
        log("Fotografie: diretta %d, TE %d, righe con cambi %d" % (n_di, n_te, n_rows))
    return n_di + n_te


# ------------------------------------------------------------- Pinnacle (pinnapi)
def pin_num(x):
    try:
        return float(x)
    except Exception:
        return None


def pin_norm(ev):
    out = {}
    for pk, p in sorted((ev.get("periods") or {}).items()):
        ml = p.get("money_line") or {}
        sp = [[pin_num(v.get("hdp")), pin_num(v.get("home")), pin_num(v.get("away")), pin_num(v.get("max"))]
              for v in (p.get("spreads") or {}).values() if isinstance(v, dict)]
        tt = [[pin_num(v.get("points")), pin_num(v.get("over")), pin_num(v.get("under")), pin_num(v.get("max"))]
              for v in (p.get("totals") or {}).values() if isinstance(v, dict)]
        out[pk] = {"d": p.get("description"), "ml": [pin_num(ml.get("home")), pin_num(ml.get("away"))],
                   "sp": sorted(sp, key=lambda r: (r[0] is None, r[0])), "tot": sorted(tt, key=lambda r: (r[0] is None, r[0]))}
    return out


def pin_main_league(name):
    n = (name or "").upper()
    return n.startswith(("ATP", "WTA")) and not any(w in n for w in ("CHALLENGER", "DOUBLES", "ITF", "UTR", "125", "EXHIBITION"))


def pinnacle_round(partite, stato):
    """Una richiesta = tutto il tabellone tennis di Pinnacle (partita + evento '(Games)' con totale e handicap game)."""
    if not PIN_KEY:
        return
    pst = stato.setdefault("pinnacle", {"sig": {}, "cnt": {}})
    t = now()
    last = pst.get("t")
    if last and (t - datetime.datetime.fromisoformat(last)).total_seconds() < PIN_OGNI_MIN * 60 - 30:
        return
    soon = [d for d in partite["diretta"].values()
            if d.get("inizio") and 0 < (datetime.datetime.fromisoformat(d["inizio"]) - t).total_seconds() < 24 * 3600]
    if not soon and not TUTTI:
        return
    day = t.strftime("%Y-%m-%d")
    if pst["cnt"].get("data") != day:
        pst["cnt"] = {"data": day, "n": 0}
    if pst["cnt"]["n"] >= PIN_CAP:
        return
    pst["cnt"]["n"] += 1
    pst["t"] = t.isoformat()
    url = "https://pinnapi.com/kit/v1/prematch/fixtures?" + urllib.parse.urlencode({"sport_id": 2})
    req = urllib.request.Request(url, headers={"x-portal-apikey": PIN_KEY, "Accept": "application/json",
                                               "User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/126.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            obj = json.loads(r.read(80_000_000).decode("utf-8", "replace"))
    except Exception as e:
        log("Pinnacle: %s" % e)
        return
    evs = [e for e in obj.get("events") or [] if pin_main_league(e.get("league_name"))]
    n_ch = 0
    for e in evs:
        eid = str(e.get("event_id"))
        norm = pin_norm(e)
        if not norm:
            continue
        sig = json.dumps(norm, sort_keys=True, separators=(",", ":"))
        if pst["sig"].get(eid, {}).get("s") != sig:
            append(day, "pinnacle", {"t": t.isoformat(), "id": eid, "padre": e.get("parent_id"), "casa": e.get("home"),
                                     "ospite": e.get("away"), "inizio": e.get("starts"), "lega": e.get("league_name"), "p": norm})
            n_ch += 1
        pst["sig"][eid] = {"s": sig, "visto": t.isoformat(), "inizio": e.get("starts")}
    lim = (t - datetime.timedelta(days=3)).isoformat()
    pst["sig"] = {k: v for k, v in pst["sig"].items() if v.get("visto", "") >= lim}
    log("Pinnacle: %d eventi ATP/WTA (con i '(Games)'), %d cambiati; richieste oggi %d/%d" % (len(evs), n_ch, pst["cnt"]["n"], PIN_CAP))


# ------------------------------------------------------------- git
def sh(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return 1, str(e)


def save_git():
    (DIR / "registro.txt").write_text("\n".join(LOG[-300:]) + "\n", encoding="utf-8")
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    sh(["git", "config", "user.name", "github-actions[bot]"])
    sh(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    sh(["git", "add", str(DIR)])
    if sh(["git", "diff", "--cached", "--quiet"])[0] == 0:
        return
    sh(["git", "commit", "-q", "-m", "Prematch tennis"])
    for _ in range(3):
        if sh(["git", "pull", "-q", "--rebase", "origin", "main"])[0] == 0 and sh(["git", "push", "-q", "origin", "HEAD:main"])[0] == 0:
            return
        time.sleep(5)
    log("salvataggio git non riuscito")


def time_left(minutes=0):
    return time.time() - T0 < (MAX_MIN - minutes) * 60


def main():
    DIR.mkdir(parents=True, exist_ok=True)
    st, html = mese.http_get(mese.DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        mese.SIGN["v"] = m.group(1)
    partite = load(DIR / "partite.json", {"diretta": {}, "te": {}})
    stato = load(DIR / "stato.json", {"diretta": {}, "te": {}})
    last_refresh = last_save = 0
    while time_left(3):
        try:
            if time.time() - last_refresh > 3600 or PROVA:
                refresh(partite)
                last_refresh = time.time()
                dump(DIR / "partite.json", partite)
            snapshot_round(partite, stato)
            pinnacle_round(partite, stato)
            # stato: solo partite ancora seguite
            stato.setdefault("pinnacle", {"sig": {}, "cnt": {}})
            for src in ("diretta", "te"):
                stato[src] = {k: v for k, v in stato[src].items() if k in partite[src]}
            dump(DIR / "stato.json", stato)
            dump(DIR / "partite.json", partite)
        except Exception:
            log("ERRORE: " + traceback.format_exc()[-800:])
        if time.time() - last_save > 1800 or PROVA:
            save_git()
            last_save = time.time()
        if PROVA:
            break
        time.sleep(300)
    save_git()
    log("Fine")


if __name__ == "__main__":
    main()
