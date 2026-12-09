#!/usr/bin/env python3
"""Prova live su diretta.it: segue le partite di singolare in corso per DURATA minuti (default 60).

Ogni 20 secondi legge il punteggio di tutte le partite di tennis del giorno (feed di diretta.it) e,
per le partite seguite, le quote (stesso servizio delle quote prematch). Registra:
  - punteggio: solo quando cambia (set, game, stato), con orario UTC
  - quote: solo i bookmaker con quote cambiate, con orario UTC
  - eventi: fine di ogni set riconosciuta dal programma (con le quote lette subito dopo)
Se ci sono i secret TELEGRAM_TOKEN_TENNIS e TELEGRAM_CHAT_ID_TENNIS manda un messaggio di prova
a ogni fine del 1° set. Se c'e' solo il token, nel report scrive gli id delle chat che hanno scritto al bot.

Uscita: data/live_prova/AAAAMMGG-HHMM/ (punteggio.jsonl.gz, quote.jsonl.gz, eventi.jsonl, report.md, campioni).
Opzioni: DURATA=60, MAX_PARTITE=10, SOLO_PRINCIPALI=0 (1 = solo ATP/WTA). Richiede mese.py.
"""
import collections
import datetime
import gzip
import json
import os
import pathlib
import re
import time
import traceback
import urllib.parse
import urllib.request

import mese

UTC = datetime.timezone.utc
DURATA = float(os.environ.get("DURATA", "60"))
MAX_P = int(os.environ.get("MAX_PARTITE", "10"))
SOLO_PRINC = os.environ.get("SOLO_PRINCIPALI") == "1"
PASSO = 20
TOKEN = os.environ.get("TELEGRAM_TOKEN_TENNIS", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID_TENNIS", "").strip()
OUT = pathlib.Path("data/live_prova") / datetime.datetime.now(UTC).strftime("%Y%m%d-%H%M")
SCORE_KEYS = ("AB", "AC", "AG", "AH", "BA", "BB", "BC", "BD", "BE", "BF", "BG", "BH", "BI", "BJ",
              "DA", "DB", "DC", "DD", "DE", "DF", "DG", "DH", "WA", "WB", "WC", "WD", "AX", "AW")
LOG = []
mese.PAUSE = 0.3


def now():
    return datetime.datetime.now(UTC)


def log(m):
    line = "[%s] %s" % (now().strftime("%H:%M:%S"), m)
    print(line, flush=True)
    LOG.append(line)


def append(name, obj):
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / name
    op = gzip.open if name.endswith(".gz") else open
    with op(p, "at", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def telegram(text):
    if not (TOKEN and CHAT):
        return False
    try:
        data = urllib.parse.urlencode({"chat_id": CHAT, "text": text}).encode()
        with urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % TOKEN, data, timeout=20) as r:
            return r.status == 200
    except Exception as e:
        log("telegram: %s" % e)
        return False


def telegram_chats():
    if not TOKEN or CHAT:
        return []
    try:
        with urllib.request.urlopen("https://api.telegram.org/bot%s/getUpdates" % TOKEN, timeout=20) as r:
            obj = json.loads(r.read().decode())
        return sorted({(str(u.get("message", {}).get("chat", {}).get("id")),
                        u.get("message", {}).get("chat", {}).get("first_name", "")) for u in obj.get("result", [])
                       if u.get("message")})
    except Exception as e:
        return [("errore", str(e))]


def day_feed():
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers(), timeout=30, attempts=2)
    if st != 200:
        return st, []
    return st, mese.parse_feed(txt)


def is_single(stage):
    s = (stage or "").upper()
    if "DOPPIO" in s or "SQUADRE" in s or "ESIBIZ" in s or "EXHIBITION" in s:
        return False
    if SOLO_PRINC:
        return s.startswith("ATP - SINGOLARE") or s.startswith("WTA - SINGOLARE")
    return "SINGOLARE" in s


def sets_of(r):
    out = []
    for a, b in (("BA", "BB"), ("BC", "BD"), ("BE", "BF"), ("BG", "BH"), ("BI", "BJ")):
        if r.get(a) not in (None, "") and r.get(b) not in (None, ""):
            out.append((int(r[a]), int(r[b])))
    return out


def set_done(a, b):
    return (max(a, b) >= 6 and abs(a - b) >= 2) or (max(a, b) == 7 and min(a, b) >= 5)


def closed_sets(r):
    """Set chiusi: punteggio da set finito e (set successivo gia' iniziato oppure partita finita)."""
    ss = sets_of(r)
    return sum(1 for i, (a, b) in enumerate(ss) if set_done(a, b) and (i < len(ss) - 1 or r.get("AB") == "3"))


def odds_compact(eid, r):
    kind, rows = mese.di_odds(eid, r.get("JA"), r.get("JB"))
    out = {}
    for o in rows:
        if o["mercato"] != "vincente":
            continue
        out.setdefault(o["bookmaker"], {})["%s|%s" % (o["periodo"], o["lato"])] = o["chiusura"]
    return kind, out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    st, html = mese.http_get(mese.DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        mese.SIGN["v"] = m.group(1)
    t0 = time.time()
    tracked = collections.OrderedDict()   # id -> info
    last_score, last_odds = {}, {}
    stats = collections.Counter()
    odds_changes = collections.Counter()   # bookmaker -> cambi durante il gioco
    ac_seen = collections.Counter()
    events = []
    saved_raw = False
    while time.time() - t0 < DURATA * 60:
        loop_t = time.time()
        try:
            st, recs = day_feed()
            stats["feed_ok" if st == 200 else "feed_err"] += 1
            live = [r for r in recs if r.get("AB") == "2" and is_single(r.get("_stage"))]
            for r in live:
                if r["AA"] not in tracked and len(tracked) < MAX_P:
                    tracked[r["AA"]] = {"g1": r.get("AE"), "g2": r.get("AF"), "torneo": r.get("_stage"),
                                        "inizio": r.get("AD"), "set_chiusi": closed_sets(r)}
                    log("Seguo %s: %s – %s (%s)" % (r["AA"], r.get("AE"), r.get("AF"), (r.get("_stage") or "")[:50]))
            byid = {r["AA"]: r for r in recs}
            for eid, info in tracked.items():
                r = byid.get(eid)
                if not r:
                    continue
                ac_seen[r.get("AC", "")] += 1
                sc = {k: r.get(k) for k in SCORE_KEYS if r.get(k) not in (None, "")}
                if sc != last_score.get(eid):
                    append("punteggio.jsonl.gz", {"t": now().isoformat(), "id": eid, "s": sc})
                    last_score[eid] = sc
                # fine set: un set e' chiuso quando ne compare uno nuovo dopo un punteggio da set finito
                ss = sets_of(r)
                closed = closed_sets(r)
                if closed > info["set_chiusi"]:
                    info["set_chiusi"] = closed
                    kind, od = odds_compact(eid, r)
                    ev = {"t": now().isoformat(), "id": eid, "evento": "fine_set_%d" % closed, "set": ss,
                          "stato": r.get("AC"), "quote_esito": kind, "quote": od}
                    append("eventi.jsonl", ev)
                    events.append(ev)
                    log("FINE SET %d: %s – %s %s" % (closed, info["g1"], info["g2"], ss))
                    if closed == 1:
                        q = "; ".join("%s %s/%s" % (b, v.get("match|1"), v.get("match|2")) for b, v in list(od.items())[:6])
                        ok = telegram("Prova tennis – fine 1° set\n%s – %s\n%s\nSet: %s\nQuote vincente: %s" % (
                            info["g1"], info["g2"], (info["torneo"] or "")[:60], ss, q or "nessuna"))
                        stats["telegram_ok" if ok else "telegram_no"] += 1
            # quote: ogni 40 secondi per le partite in corso seguite
            if int((loop_t - t0) / PASSO) % 2 == 0:
                for eid, info in tracked.items():
                    r = byid.get(eid)
                    if not r or r.get("AB") != "2":
                        continue
                    if not saved_raw:
                        q = "?_hash=oce&eventId=%s&projectId=400&geoIpCode=IT&geoIpSubdivisionCode=" % eid
                        s2, raw = mese.http_get(mese.ODDS_URL + q, {"Origin": mese.DI, "Referer": mese.DI + "/"})
                        (OUT / "campione_quote_live.json").write_text((raw or "")[:300000], encoding="utf-8")
                        saved_raw = True
                    kind, od = odds_compact(eid, r)
                    stats["quote_" + kind] += 1
                    prev = last_odds.setdefault(eid, {})
                    ch = {b: v for b, v in od.items() if prev.get(b) != v}
                    if ch:
                        if prev:
                            for b in ch:
                                odds_changes[b] += 1
                        append("quote.jsonl.gz", {"t": now().isoformat(), "id": eid, "b": ch})
                        prev.update(ch)
        except Exception:
            log("ERRORE " + traceback.format_exc()[-600:])
        time.sleep(max(1, PASSO - (time.time() - loop_t)))
    # report
    L = ["# Prova live diretta.it – %s" % OUT.name, "",
         "- Durata: %.0f minuti, passo %d secondi; letture feed ok %d, errori %d" % (DURATA, PASSO, stats["feed_ok"], stats["feed_err"]),
         "- Partite seguite: %d" % len(tracked),
         "- Letture quote: %s" % {k[6:]: v for k, v in stats.items() if k.startswith("quote_")},
         "- **Cambi di quota durante il gioco per bookmaker** (vincente): %s" % (dict(odds_changes.most_common()) or "nessuno"),
         "- Codici di stato (AC) visti: %s" % dict(ac_seen),
         "- Fine set riconosciute: %d" % len(events),
         "- Telegram: %s" % ({k: v for k, v in stats.items() if k.startswith("telegram")} or "non configurato"), ""]
    chats = telegram_chats()
    if chats:
        L += ["Chat che hanno scritto al bot (id, nome): %s" % chats, ""]
    L += ["## Partite", ""] + ["- %s: %s – %s (%s)" % (k, v["g1"], v["g2"], (v["torneo"] or "")[:60]) for k, v in tracked.items()]
    L += ["", "## Fine set", ""]
    for e in events:
        L.append("- %s %s %s set %s, quote: %s" % (e["t"][11:19], e["id"], e["evento"], e["set"],
                                                    {b: v for b, v in list(e["quote"].items())[:5]}))
    L += ["", "## Registro", "", "```"] + LOG[-120:] + ["```"]
    (OUT / "report.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()
