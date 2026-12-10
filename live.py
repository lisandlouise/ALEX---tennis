#!/usr/bin/env python3
"""Registrazione live tennis + notifiche Telegram (fine 1° set e 1° game del 2° set).

Ogni 15 secondi, per le partite ATP/WTA in corso (singolare):
  - punteggio game per game dal punto per punto di diretta.it (fonte piu' veloce)
  - ogni 30 secondi quote live del vincente match dei book italiani (Sisal, SNAI, Eurobet, Betsson,
    GoldBet/Lottomatica/Betflag/Planetwin, bet365.it quando c'e')
  - alla fine del 1° set e dopo il 1° game del 2° set: fotografia delle quote e messaggio Telegram
Le quote prematch di chiusura si leggono una volta all'inizio (durante la partita diretta.it restituisce
ancora la chiusura prematch).

Notifica (provvisoria, finche' la chat di analisi non fornisce il modello): se il favorito prematch ha perso
il 1° set, frequenza storica di rimonta per fascia di quota (dati AXEL 2022-2026) e confronto con la quota live.

Uscita: data/live/AAAA-MM-GG/{punteggio,quote}.jsonl.gz, eventi.jsonl; data/live/registro.txt
Secret: TELEGRAM_TOKEN_TENNIS, TELEGRAM_CHAT_ID_TENNIS. Opzioni: FILTRO=tutti (anche Challenger/ITF),
MAX_MINUTI (default 335), NOTIFICHE=0 per non mandare messaggi. Richiede mese.py.
"""
import datetime
import gzip
import json
import os
import pathlib
import re
import subprocess
import time
import traceback
import urllib.parse
import urllib.request

import mese

UTC = datetime.timezone.utc
MAX_MIN = float(os.environ.get("MAX_MINUTI", "335"))
TUTTI = os.environ.get("FILTRO") == "tutti"
NOTIFY = os.environ.get("NOTIFICHE", "1") != "0"
TOKEN = os.environ.get("TELEGRAM_TOKEN_TENNIS", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID_TENNIS", "").strip()
DIR = pathlib.Path("data/live")
LIVE_URL = "https://400.ds.lsapp.eu/pq_graphql"
BOOKS_IT = {419: "bet365.it", 159: "Sisal", 199: "SNAI", 322: "Eurobet", 773: "Betsson", 188: "GoldBet",
            335: "Lottomatica", 823: "Betflag", 467: "Planetwin"}
CLONI = {"Lottomatica", "Betflag", "Planetwin"}          # stesse quote di GoldBet: non ripetute nel messaggio
# Favorito prematch che perde il 1° set (Bo3): rimonta storica per fascia di quota (dati AXEL, provvisorio)
RIMONTA = [(1.15, 0.49), (1.30, 0.42), (1.50, 0.34), (1.70, 0.29), (2.00, 0.21)]
T0 = time.time()
LOG = []
mese.PAUSE = 0.15


def now():
    return datetime.datetime.now(UTC)


def log(m):
    line = "[%s] %s" % (now().strftime("%Y-%m-%d %H:%M:%S"), m)
    print(line, flush=True)
    LOG.append(line)
    del LOG[:-500]


def time_left(minutes=0):
    return time.time() - T0 < (MAX_MIN - minutes) * 60


def append(name, obj):
    p = DIR / now().strftime("%Y-%m-%d") / name
    p.parent.mkdir(parents=True, exist_ok=True)
    op = gzip.open if name.endswith(".gz") else open
    with op(p, "at", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def telegram(text):
    if not (NOTIFY and TOKEN and CHAT):
        return "spento"
    try:
        data = urllib.parse.urlencode({"chat_id": CHAT, "text": text}).encode()
        with urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % TOKEN, data, timeout=20) as r:
            return "ok" if r.status == 200 else "HTTP %s" % r.status
    except Exception as e:
        return "errore %s" % e


# ------------------------------------------------------------------ partite
def is_main(stage):
    s = (stage or "").upper()
    if any(w in s for w in ("DOPPIO", "SQUADRE", "ESIBIZ", "NEXT GEN", "UNITED CUP", "DAVIS", "BILLIE", "LAVER", "HOPMAN")):
        return False
    if TUTTI:
        return "SINGOLARE" in s
    return s.startswith("ATP - SINGOLARE") or s.startswith("WTA - SINGOLARE")


def live_list():
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers(), attempts=2)
    if st != 200:
        return None
    return [r for r in mese.parse_feed(txt) if r.get("AB") == "2" and is_main(r.get("_stage"))]


def prematch_close(eid, hp, ap):
    """Quote prematch di chiusura (durante la partita il servizio prematch restituisce la chiusura)."""
    kind, rows = mese.di_odds(eid, hp, ap)
    out = {}
    for o in rows:
        if o["mercato"] == "vincente" and o["periodo"] == "match" and o["chiusura"]:
            out.setdefault(o["bookmaker"], {})[o["lato"]] = o["chiusura"]
    return {b: (v["1"], v["2"]) for b, v in out.items() if "1" in v and "2" in v}


def live_odds(eid, bid):
    q = "?_hash=ole2&eventId=%s&bookmakerId=%d&betType=HOME_AWAY&betScope=FULL_TIME" % (eid, bid)
    st, txt = mese.http_get(LIVE_URL + q, {"Origin": mese.DI, "Referer": mese.DI + "/", "Accept": "application/json"}, attempts=1)
    if st != 200:
        return None
    try:
        ov = json.loads(txt)["data"]["findLiveOddsForBookmaker"]["eventOddsOverview"]
    except Exception:
        return None
    if not ov:
        return None
    h, a = ov.get("home") or {}, ov.get("away") or {}
    return {"q1": mese.fnum(h.get("value")), "q2": mese.fnum(a.get("value")),
            "attive": bool(h.get("active")) and bool(a.get("active")),
            "p1": h.get("eventParticipantId"), "p2": a.get("eventParticipantId")}


def all_live_odds(m):
    out = {}
    for bid, name in BOOKS_IT.items():
        v = live_odds(m["id"], bid)
        if v and v["q1"] and v["q2"]:
            if v["p1"] and m.get("hp") and v["p1"] != m["hp"]:      # ordine dei giocatori invertito
                v["q1"], v["q2"] = v["q2"], v["q1"]
            out[name] = v
    return out


def set_done(a, b):
    return (max(a, b) >= 6 and abs(a - b) >= 2) or (max(a, b) == 7 and min(a, b) >= 5)


def score_state(eid):
    rows = mese.di_pbp(eid)
    games, tb = mese.split_pbp(rows)
    sets = []
    for g in games:
        if not sets or sets[-1]["nome"] != g["set"]:
            sets.append({"nome": g["set"], "games": []})
        sets[-1]["games"].append(g)
    return games, tb, sets


# ------------------------------------------------------------------ messaggi
def fav_info(m):
    pre = m.get("pre") or {}
    if not pre:
        return None
    q1 = sum(v[0] for v in pre.values()) / len(pre)
    q2 = sum(v[1] for v in pre.values()) / len(pre)
    return (1, q1, q2) if q1 <= q2 else (2, q2, q1)


def odds_line(od, side=None):
    parts = []
    for b, v in od.items():
        if b in CLONI:
            continue
        name = "GoldBet (+cloni)" if b == "GoldBet" else b
        parts.append("%s %.2f/%.2f%s" % (name, v["q1"], v["q2"], "" if v["attive"] else " (sospesa)"))
    return "\n".join(parts) if parts else "nessuna quota live"


def message_set1(m, s1, od, server_next):
    g1, g2 = m["g1"], m["g2"]
    a, b = s1
    winner = g1 if a > b else g2
    L = ["🎾 FINE 1° SET", "%s – %s" % (g1, g2), m["torneo"][:70], "",
         "1° set: %d-%d (%s)" % (a, b, winner)]
    if server_next:
        L.append("Al servizio nel 2° set: %s" % (g1 if server_next == "1" else g2))
    fi = fav_info(m)
    if fi:
        side, qfav, qdog = fi
        fav = g1 if side == 1 else g2
        L.append("Prematch (media chiusura): %s %.2f" % (fav, qfav))
        lost = (side == 1 and a < b) or (side == 2 and a > b)
        if lost and qfav < 2.0:
            p = next(pr for lim, pr in RIMONTA if qfav <= lim)
            fair = 1 / p
            best = max((v["q1"] if side == 1 else v["q2"]) for v in od.values()) if od else None
            L += ["", "Il favorito ha perso il 1° set.",
                  "Storico (provvisorio): rimonta %d%% → quota giusta %.2f" % (round(p * 100), fair)]
            if best:
                L.append("Migliore quota live su %s: %.2f → valore %+d%%" % (fav, best, round((p * best - 1) * 100)))
    L += ["", "Quote live vincente (%s / %s):" % (g1.split()[0], g2.split()[0]), odds_line(od)]
    return "\n".join(L)


def message_game1(m, game, od):
    g1, g2 = m["g1"], m["g2"]
    held = game["serve"] == game["vince"]
    srv = g1 if game["serve"] == "1" else g2
    L = ["🎾 2° SET, 1° GAME", "%s – %s" % (g1, g2),
         "%s %s il servizio (%s-%s)" % (srv, "tiene" if held else "PERDE", game["game_g1"], game["game_g2"]),
         "", "Quote live vincente (%s / %s):" % (g1.split()[0], g2.split()[0]), odds_line(od)]
    return "\n".join(L)


# ------------------------------------------------------------------ git
def sh(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return r.returncode
    except Exception:
        return 1


def save_git():
    DIR.mkdir(parents=True, exist_ok=True)
    (DIR / "registro.txt").write_text("\n".join(LOG[-400:]) + "\n", encoding="utf-8")
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    sh(["git", "config", "user.name", "github-actions[bot]"])
    sh(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    sh(["git", "add", str(DIR)])
    if sh(["git", "diff", "--cached", "--quiet"]) == 0:
        return
    sh(["git", "commit", "-q", "-m", "Live tennis"])
    for _ in range(3):
        if sh(["git", "pull", "-q", "--rebase", "origin", "main"]) == 0 and sh(["git", "push", "-q", "origin", "HEAD:main"]) == 0:
            return
        time.sleep(5)


# ------------------------------------------------------------------ ciclo
def main():
    st, html = mese.http_get(mese.DI + "/tennis/")
    mm = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if mm:
        mese.SIGN["v"] = mm.group(1)
    stato_p = DIR / "stato.json"
    try:
        saved = json.loads(stato_p.read_text(encoding="utf-8"))
        age = (now() - datetime.datetime.fromisoformat(saved.get("_salvato", "2000-01-01T00:00:00+00:00"))).total_seconds()
        # stato vecchio (esecuzione precedente finita da piu' di 15 minuti): non si usa, per non mandare notifiche in ritardo
        tracked = {k: v for k, v in saved.items() if not k.startswith("_")} if age < 900 else {}
    except Exception:
        tracked = {}
    tracked = {k: v for k, v in tracked.items() if is_main(v.get("torneo"))}
    log("Avvio: notifiche %s, filtro %s" % ("attive" if (NOTIFY and TOKEN and CHAT) else "spente", "tutti" if TUTTI else "ATP/WTA"))
    last_list = last_save = 0
    tick = 0
    while time_left(2):
        lt = time.time()
        try:
            if time.time() - last_list > 60:
                lst = live_list()
                last_list = time.time()
                if lst is not None:
                    ids = set()
                    for r in lst:
                        ids.add(r["AA"])
                        if r["AA"] not in tracked:
                            tracked[r["AA"]] = {"id": r["AA"], "g1": r.get("AE", ""), "g2": r.get("AF", ""),
                                                "torneo": r.get("_stage", ""), "hp": r.get("JA"), "ap": r.get("JB"),
                                                "eventi": [], "n_game": 0}
                            m = tracked[r["AA"]]
                            m["pre"] = prematch_close(m["id"], m["hp"], m["ap"])
                            # partita gia' avanti quando la vediamo: niente notifiche per i momenti gia' passati
                            _, _, ss = score_state(m["id"])
                            if ss:
                                l1 = ss[0]["games"][-1]
                                if len(ss) > 1 or set_done(int(l1["game_g1"] or 0), int(l1["game_g2"] or 0)):
                                    m["eventi"].append("fine_set1")
                                if len(ss) > 1 and ss[1]["games"]:
                                    m["eventi"].append("game1_set2")
                            log("Nuova partita: %s – %s (%s), prematch %d book" % (m["g1"], m["g2"], m["torneo"][:50], len(m["pre"])))
                    for eid in list(tracked):
                        if eid not in ids:
                            tracked[eid]["fuori"] = tracked[eid].get("fuori", 0) + 1
                            if tracked[eid]["fuori"] >= 3:      # finita (3 controlli di fila senza "in corso")
                                log("Fine partita: %s – %s" % (tracked[eid]["g1"], tracked[eid]["g2"]))
                                del tracked[eid]
                        else:
                            tracked[eid]["fuori"] = 0
            for eid, m in list(tracked.items()):
                if m.get("fuori", 0) > 0 or not last_list:
                    continue      # solo partite viste "in corso" nell'ultimo controllo
                games, tb, sets = score_state(eid)
                if len(games) != m["n_game"]:
                    m["n_game"] = len(games)
                    if games:
                        g = games[-1]
                        append("punteggio.jsonl.gz", {"t": now().isoformat(), "id": eid, "set": g["set"], "game": g["game"],
                                                      "g1": g["game_g1"], "g2": g["game_g2"], "serve": g["serve"],
                                                      "vince": g["vince"], "tiebreak": g.get("tiebreak", 0)})
                od = None
                # fine del 1° set
                if sets and "fine_set1" not in m["eventi"]:
                    s1 = sets[0]["games"][-1]
                    a, b = int(s1["game_g1"] or 0), int(s1["game_g2"] or 0)
                    if set_done(a, b) or len(sets) > 1:
                        m["eventi"].append("fine_set1")
                        od = all_live_odds(m)
                        last_g = sets[0]["games"][-1]
                        if last_g.get("tiebreak"):
                            tbs = [p for p in tb if p["set"] == sets[0]["nome"]]
                            server_next = ("2" if tbs[0]["serve"] == "1" else "1") if tbs else ""
                        else:
                            server_next = "2" if last_g["serve"] == "1" else "1"
                        msg = message_set1(m, (a, b), od, server_next)
                        res = telegram(msg)
                        append("eventi.jsonl", {"t": now().isoformat(), "id": eid, "evento": "fine_set1", "set1": [a, b],
                                                "serve_dopo": server_next, "pre": m.get("pre"), "live": od, "telegram": res})
                        log("FINE 1° SET %s – %s %d-%d, telegram %s" % (m["g1"], m["g2"], a, b, res))
                # primo game del 2° set
                if len(sets) > 1 and sets[1]["games"] and "game1_set2" not in m["eventi"]:
                    m["eventi"].append("game1_set2")
                    od = all_live_odds(m)
                    g = sets[1]["games"][0]
                    res = telegram(message_game1(m, g, od))
                    append("eventi.jsonl", {"t": now().isoformat(), "id": eid, "evento": "game1_set2", "game": g,
                                            "live": od, "telegram": res})
                # quote live ogni 30 secondi
                if od is None and tick % 2 == 0:
                    od = all_live_odds(m)
                if od is not None:
                    sig = json.dumps({b: (v["q1"], v["q2"], v["attive"]) for b, v in od.items()}, sort_keys=True)
                    if sig != m.get("sig"):
                        m["sig"] = sig
                        append("quote.jsonl.gz", {"t": now().isoformat(), "id": eid, "n_game": m["n_game"],
                                                  "q": {b: [v["q1"], v["q2"], int(v["attive"])] for b, v in od.items()}})
            stato_p.parent.mkdir(parents=True, exist_ok=True)
            stato_p.write_text(json.dumps(dict(tracked, _salvato=now().isoformat()), ensure_ascii=False), encoding="utf-8")
        except Exception:
            log("ERRORE " + traceback.format_exc()[-600:])
        tick += 1
        if time.time() - last_save > 1800:
            save_git()
            last_save = time.time()
        time.sleep(max(1, 15 - (time.time() - lt)))
    save_git()
    log("Fine esecuzione")


if __name__ == "__main__":
    main()
