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
import math
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import traceback

import bot_tennis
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
TOKEN = os.environ.get("TELEGRAM_TOKEN_TENNIS", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID_TENNIS", "").strip()
AP_SOGLIA = float(os.environ.get("APERTURA_SOGLIA", "1.04"))     # quota x p_Pinnacle corretta
AP_MAX = float(os.environ.get("APERTURA_MAX", "1.25"))           # oltre: probabile errore di quota
AP_P_MIN = float(os.environ.get("APERTURA_P_MIN", "0.25"))       # sfavoriti estremi esclusi (negativi nello studio)
AP_ORE = float(os.environ.get("APERTURA_ORE", "3"))              # si valuta nelle prime ore dopo l'apertura del book
PIN_MAX_ETA_MIN = 90
UN_SOGLIA = float(os.environ.get("UNDER_SOGLIA", "1.02"))         # quota under book x p_under Pinnacle (stessa linea)
UN_MAX = float(os.environ.get("UNDER_MAX", "1.20"))
UN_ORE = float(os.environ.get("UNDER_ORE", "2"))                  # valutato nelle ultime ore prima dell'inizio (vicino alla chiusura)                                              # Pinnacle piu' vecchio di cosi': si aggiorna da TE
CLONI = {"Lottomatica": "GoldBet", "BetflagIT": "GoldBet", "Planetwin365": "GoldBet"}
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


def telegram(text):
    if not (TOKEN and CHAT):
        return "spento"
    try:
        data = urllib.parse.urlencode({"chat_id": CHAT, "text": text}).encode()
        with urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % TOKEN, data, timeout=20) as r:
            return "ok" if r.status == 200 else "HTTP %s" % r.status
    except Exception as e:
        return "errore %s" % e


def p_corretta(q1, q2):
    """Pinnacle senza margine (proporzionale), poi correzione favorito-sfavorito (tennis-testa-a-testa-v1)."""
    p = (1 / q1) / (1 / q1 + 1 / q2)
    p = min(0.999, max(0.001, p))
    z = 1.099 * math.log(p / (1 - p)) - 0.011
    return 1 / (1 + math.exp(-z))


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


def refresh(partite, with_te=True):
    slugs = main_slugs()
    n_te = n_di = 0
    for d in di_upcoming():
        old = partite["diretta"].get(d["id"], {})
        old.update(d)
        partite["diretta"][d["id"]] = old
        n_di += 1
    for off in ((0, 1, 2) if with_te else ()):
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
    return 10 if h <= 2 else 30     # diretta: ogni 30 minuti (le aperture dei book contano), ultime 2 ore ogni 10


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


def te_snapshot(tid, m, stato, day):
    """Una fotografia TE di una partita. Ritorna 1/0 (righe scritte) oppure None se non riuscita."""
    try:
        r = mese.te_match(tid, m)
    except Exception as e:
        log("TE %s: %s" % (tid, e))
        return None
    time.sleep(2.0)
    st = stato["te"].setdefault(tid, {"sig": {}})
    st["t"] = now().isoformat()
    if "errore" in r:
        log("TE %s: %s" % (tid, r["errore"]))
        return None
    for k in ("inizio_utc", "g1", "g2", "g1_te", "g2_te", "turno"):
        if r.get(k):
            m[k] = r[k]
    if m.get("inizio_utc") and datetime.datetime.fromisoformat(m["inizio_utc"]) <= now():
        return None
    odds = [o for o in r["odds"] if not o["dopo_inizio"]]
    pin = {o["lato"]: o["chiusura"] for o in odds if o["bookmaker"] == "Pinnacle" and o["mercato"] == "vincente"}
    if pin.get("1") and pin.get("2"):
        st["pin"] = [pin["1"], pin["2"], st["t"]]
    ch = changed(st["sig"], compact_te(odds))
    if ch:
        append(day, "te", {"t": st["t"], "id": tid, "b": ch})
        return 1
    return 0


def pin_prob(d, stato, partite, day, refresh_te=True):
    """Probabilita' Pinnacle (corretta) del giocatore 1 di diretta: dalla fonte piu' recente (TE o pinnapi)."""
    cands = []
    tid = d.get("te_id")
    if tid and stato["te"].get(tid, {}).get("pin"):
        q1, q2, t = stato["te"][tid]["pin"]
        if d.get("invertiti"):
            q1, q2 = q2, q1
        cands.append((t, q1, q2, "via TennisExplorer"))
    pid = d.get("pin_id")
    ml = stato.get("pinnacle", {}).get("ml", {}).get(pid) if pid else None
    if ml:
        q1, q2, t = ml
        if d.get("pin_inv"):
            q1, q2 = q2, q1
        cands.append((t, q1, q2, "via pinnapi"))
    best = max(cands) if cands else None
    age = (now() - datetime.datetime.fromisoformat(best[0])).total_seconds() / 60 if best else None
    if (best is None or age > PIN_MAX_ETA_MIN) and refresh_te and tid and tid in partite["te"]:
        if te_snapshot(tid, partite["te"][tid], stato, day) is not None:
            return pin_prob(d, stato, partite, day, refresh_te=False)
    if best is None or age > PIN_MAX_ETA_MIN or not best[1] or not best[2]:
        return None
    return p_corretta(best[1], best[2]), best[1], best[2], best[3], round(age)


def opening_check(did, d, st, comp, partite, stato, day):
    """Aperture dei book italiani sul vincente: orario della prima comparsa + avviso se c'e' valore."""
    t = now()
    ap = st.setdefault("aperti", {})
    alerted = st.setdefault("avvisi", [])
    cands = []
    for book, v in comp.items():
        q1, q2 = v.get("vincente|match||1"), v.get("vincente|match||2")
        if not (q1 and q2):
            continue
        if book not in ap:
            ap[book] = t.isoformat()
            append(day, "aperture", {"t": ap[book], "id": did, "book": book, "q1": q1, "q2": q2,
                                     "partita": "%s – %s" % (d.get("g1"), d.get("g2")), "inizio": d.get("inizio"),
                                     "primo_controllo": st.get("n", 0) <= 1})
        if (t - datetime.datetime.fromisoformat(ap[book])).total_seconds() <= AP_ORE * 3600:
            cands.append((book, q1, q2))
    if not cands:
        return
    pp = pin_prob(d, stato, partite, day)
    if not pp:
        return
    p1, pq1, pq2, fonte, age = pp
    for book, q1, q2 in cands:
        grp = CLONI.get(book, book)
        for side, q, p in (("1", q1, p1), ("2", q2, 1 - p1)):
            key = "%s|%s" % (grp, side)
            val = q * p
            if key in alerted or p < AP_P_MIN or not (AP_SOGLIA <= val <= AP_MAX):
                continue
            alerted.append(key)
            gname = d.get("g1") if side == "1" else d.get("g2")
            clones = sorted(b for b in comp if CLONI.get(b, b) == grp)
            msg = "\n".join(["📈 APERTURA CON VALORE (giocata finta)", "%s – %s" % (d.get("g1"), d.get("g2")),
                             (d.get("torneo") or "")[:70], "Inizio: %s UTC" % (d.get("inizio") or "")[:16].replace("T", " "), "",
                             "%s: %s a %.2f" % ("/".join(clones), gname, q),
                             "Quota giusta (Pinnacle corretto): %.2f → valore %+.1f%%" % (1 / p, (val - 1) * 100),
                             "Pinnacle %.2f / %.2f (%s, %d min fa)" % (pq1, pq2, fonte, age),
                             "Apertura del book: %s UTC" % ap[book][11:16]])
            stake, eur, pausa = bot_tennis.stake_text("TN_APERTURA")
            msg += "\n" + stake
            ref = "%s|%s|%d|%d" % (did, side, round(q * 100), round(p * 1000))
            mid = bot_tennis.send(msg, None if pausa else bot_tennis.play_buttons("AP", ref))
            res = "ok" if mid else ("spento" if not (TOKEN and CHAT) else "errore")
            rec = {"t": t.isoformat(), "id": did, "te_id": d.get("te_id"), "pin_id": d.get("pin_id"), "book": book,
                   "gruppo": clones, "lato": side, "giocatore": gname, "quota": q, "p_pinnacle": p, "valore": round(val, 4),
                   "pinnacle": [pq1, pq2], "fonte": fonte, "eta_pinnacle_min": age, "apertura_book": ap[book],
                   "inizio": d.get("inizio"), "partita": "%s – %s" % (d.get("g1"), d.get("g2")), "torneo": d.get("torneo"),
                   "telegram": res}
            with open(DIR / "giocate_aperture.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            log("AVVISO apertura: %s %s %.2f valore %.3f (%s)" % (book, gname, q, val, res))


def under_check(did, d, st, comp, stato, day):
    """Under totale game: quota under di un book italiano sulla stessa linea di Pinnacle (evento '(Games)')
    x probabilita' under Pinnacle senza margine >= 1,02; una giocata per partita (la migliore), nelle ultime ore."""
    if st.get("avviso_under") or not d.get("pin_id") or not d.get("inizio"):
        return
    h = (datetime.datetime.fromisoformat(d["inizio"]) - now()).total_seconds() / 3600
    if not (0 < h <= UN_ORE):
        return
    tot = stato.get("pinnacle", {}).get("tot", {}).get(d["pin_id"])
    if not tot:
        return
    lines, tp = tot
    age = (now() - datetime.datetime.fromisoformat(tp)).total_seconds() / 60
    if age > PIN_MAX_ETA_MIN:
        return
    pin = {round(l, 1): (o, u, mx) for l, o, u, mx in lines if l and o and u}
    best = None
    for book, v in comp.items():
        for k, q in v.items():
            mk, per, line, side = k.split("|")
            if mk != "totale_game" or per != "match" or side != "2" or not q:
                continue
            try:
                ln = round(float(line), 1)
            except ValueError:
                continue
            if ln not in pin:
                continue
            o, u, mx = pin[ln]
            pu = (1 / u) / (1 / o + 1 / u)
            val = q * pu
            if UN_SOGLIA <= val <= UN_MAX and (best is None or val > best[3]):
                best = (book, ln, q, val, pu, o, u, mx)
    if not best:
        return
    book, ln, q, val, pu, o, u, mx = best
    st["avviso_under"] = {"book": book, "linea": ln, "quota": q}
    clones = sorted(b for b in comp if CLONI.get(b, b) == CLONI.get(book, book))
    msg = "\n".join(["📉 UNDER TOTALE GAME (giocata finta)", "%s – %s" % (d.get("g1"), d.get("g2")), (d.get("torneo") or "")[:70],
                     "Inizio: %s UTC" % (d.get("inizio") or "")[:16].replace("T", " "), "",
                     "%s: under %.1f a %.2f" % ("/".join(clones), ln, q),
                     "Pinnacle stessa linea: over %.2f / under %.2f (max %s) → p under %.1f%%" % (o, u, mx, pu * 100),
                     "Valore %+.1f%% (Pinnacle %d min fa)" % ((val - 1) * 100, age)])
    stake, eur, pausa = bot_tennis.stake_text("TN_UNDER")
    msg += "\n" + stake
    ref = "%s|%d|%d|%d" % (did, round(ln * 10), round(q * 100), round(pu * 1000))
    mid = bot_tennis.send(msg, None if pausa else bot_tennis.play_buttons("UN", ref))
    res = "ok" if mid else ("spento" if not (TOKEN and CHAT) else "errore")
    rec = {"t": now().isoformat(), "id": did, "te_id": d.get("te_id"), "pin_id": d.get("pin_id"), "book": book, "gruppo": clones,
           "puntata_suggerita": eur, "linea": ln, "quota_under": q, "p_under_pinnacle": pu, "valore": round(val, 4), "pinnacle": [o, u, mx],
           "eta_pinnacle_min": round(age), "inizio": d.get("inizio"), "partita": "%s – %s" % (d.get("g1"), d.get("g2")),
           "torneo": d.get("torneo"), "telegram": res}
    with open(DIR / "giocate_under.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    log("AVVISO under: %s %s under %.1f a %.2f valore %.3f (%s)" % (rec["partita"], book, ln, q, val, res))


def close_alerts(partite, stato):
    """A inizio partita: quota di chiusura del book e di Pinnacle per le giocate finte (CLV). L'esito si unisce dallo storico."""
    t = now()
    for did, st in stato["diretta"].items():
        if not (st.get("avvisi") or st.get("avviso_under")) or st.get("chiuso"):
            continue
        d = partite["diretta"].get(did, {})
        if not d.get("inizio") or datetime.datetime.fromisoformat(d["inizio"]) > t:
            continue
        st["chiuso"] = t.isoformat()
        books = {b: json.loads(sig) for b, sig in st.get("sig", {}).items()}
        out = {b: [v.get("vincente|match||1"), v.get("vincente|match||2")] for b, v in books.items()}
        pp = pin_prob(d, stato, partite, t.strftime("%Y-%m-%d"), refresh_te=False)
        rec = {"t": t.isoformat(), "id": did, "chiusura_book": out,
               "pinnacle_chiusura": [pp[1], pp[2]] if pp else None, "p_pinnacle_chiusura_g1": pp[0] if pp else None}
        au = st.get("avviso_under")
        if au:
            ln = au["linea"]
            rec["under"] = {"linea": ln, "chiusura_book": {b: v.get("totale_game|match|%s|2" % ln) for b, v in books.items()
                                                           if v.get("totale_game|match|%s|2" % ln)},
                            "pinnacle_chiusura": stato.get("pinnacle", {}).get("tot", {}).get(d.get("pin_id"))}
        with open(DIR / "giocate_aperture_chiusure.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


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
        comp = compact_di(rows)
        ch = changed(st["sig"], comp)
        if ch:
            append(day, "diretta", {"t": st["t"], "id": did, "b": ch})
            n_rows += 1
        st.setdefault("primo", st["t"])
        try:
            opening_check(did, d, st, comp, partite, stato, day)
            under_check(did, d, st, comp, stato, day)
        except Exception:
            log("ERRORE avvisi: " + traceback.format_exc()[-400:])
        n_di += 1
        if not time_left(5):
            break
    for tid, m in sorted(partite["te"].items(), key=lambda kv: kv[1].get("inizio_utc") or ""):
        if not due(stato["te"], tid, m.get("inizio_utc") or (now() + datetime.timedelta(hours=12)).isoformat(), te=True):
            continue
        r = te_snapshot(tid, m, stato, day)
        if r is None:
            continue
        n_te += 1
        n_rows += r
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
        if e.get("parent_id") and (norm.get("num_0") or {}).get("tot"):
            pst.setdefault("tot", {})[str(e["parent_id"])] = [norm["num_0"]["tot"], t.isoformat()]
        ml = (norm.get("num_0") or {}).get("ml") or [None, None]
        if not e.get("parent_id") and ml[0] and ml[1]:
            pst.setdefault("ml", {})[eid] = [ml[0], ml[1], t.isoformat()]
            for did, d in partite["diretta"].items():
                if d.get("pin_id") or not d.get("inizio") or not e.get("starts"):
                    continue
                gap = abs((datetime.datetime.fromisoformat(d["inizio"]) - datetime.datetime.fromisoformat(
                    e["starts"].replace("Z", "+00:00"))).total_seconds())
                if gap > 36 * 3600:
                    continue
                a = mese.same_player(d["g1"], e.get("home", "")) and mese.same_player(d["g2"], e.get("away", ""))
                b = mese.same_player(d["g1"], e.get("away", "")) and mese.same_player(d["g2"], e.get("home", ""))
                if a or b:
                    d["pin_id"], d["pin_inv"] = eid, int(b and not a)
                    break
    lim = (t - datetime.timedelta(days=3)).isoformat()
    pst["sig"] = {k: v for k, v in pst["sig"].items() if v.get("visto", "") >= lim}
    pst["ml"] = {k: v for k, v in pst.get("ml", {}).items() if v[2] >= lim}
    pst["tot"] = {k: v for k, v in pst.get("tot", {}).items() if v[1] >= lim}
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
    last_refresh = last_te = last_save = 0
    while time_left(3):
        try:
            if time.time() - last_refresh > 1200 or PROVA:      # nuove partite diretta ogni 20 minuti, TE ogni ora
                with_te = time.time() - last_te > 3600 or PROVA
                refresh(partite, with_te)
                last_refresh = time.time()
                if with_te:
                    last_te = time.time()
                dump(DIR / "partite.json", partite)
            pinnacle_round(partite, stato)
            snapshot_round(partite, stato)
            close_alerts(partite, stato)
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
