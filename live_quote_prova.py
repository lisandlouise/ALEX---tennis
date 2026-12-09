#!/usr/bin/env python3
"""Quarta prova live: legge le quote LIVE dei book italiani con la richiesta trovata nella prova 3
(_hash=ole2 su 400.ds.lsapp.eu: una richiesta per partita x bookmaker x mercato) e il punteggio dal
punto per punto (df_mh, la fonte piu' veloce). Per DURATA minuti (default 25), 3 partite in corso, ogni 15 secondi.

Registra: quali book italiani rispondono, su quali mercati (vincente match, 1° set, 2° set), quanto spesso cambiano
le quote e quanto tempo passa tra la fine di un game nel punto per punto e il primo cambio di quota.
Se i secret Telegram ci sono, manda un messaggio di prova alla prima fine set (e, se manca l'id della chat,
scrive nel report gli id delle chat che hanno scritto al bot).
Uscita: data/live_prova/AAAAMMGG-HHMM-d/. Richiede mese.py.
"""
import collections
import datetime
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
DURATA = float(os.environ.get("DURATA", "25"))
OUT = pathlib.Path("data/live_prova") / (datetime.datetime.now(UTC).strftime("%Y%m%d-%H%M") + "-d")
LIVE_URL = "https://400.ds.lsapp.eu/pq_graphql"
BOOKS = {419: "bet365.it", 159: "Sisal", 199: "SNAI", 188: "GoldBet", 335: "Lottomatica", 322: "Eurobet.it",
         467: "Planetwin365", 823: "BetflagIT", 773: "BetssonIT", 372: "WilliamHill.it", 53: "bwin.it",
         1185: "DAZN Bet IT", 897: "Netwin", 1273: "Marathonbet.it"}
SCOPES = ("FULL_TIME", "FIRST_SET", "SECOND_SET")
TOKEN = os.environ.get("TELEGRAM_TOKEN_TENNIS", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID_TENNIS", "").strip()
LOG = []
mese.PAUSE = 0.1


def now():
    return datetime.datetime.now(UTC)


def log(m):
    line = "[%s] %s" % (now().strftime("%H:%M:%S"), m)
    print(line, flush=True)
    LOG.append(line)


def live_odds(eid, book, scope):
    q = "?_hash=ole2&eventId=%s&bookmakerId=%d&betType=HOME_AWAY&betScope=%s" % (eid, book, scope)
    st, txt = mese.http_get(LIVE_URL + q, {"Origin": mese.DI, "Referer": mese.DI + "/", "Accept": "application/json"}, attempts=1)
    if st != 200:
        return "HTTP %s" % st, None
    try:
        ov = json.loads(txt)["data"]["findLiveOddsForBookmaker"]["eventOddsOverview"]
    except Exception:
        return "formato", None
    if not ov:
        return "vuoto", None
    h, a = ov.get("home") or {}, ov.get("away") or {}
    return "ok", (mese.fnum(h.get("value")), mese.fnum(a.get("value")), bool(h.get("active")) and bool(a.get("active")))


def menu_books(eid):
    q = "?_hash=lobtm&eventId=%s&projectId=400&geoIpCode=IT&geoIpSubdivisionCode=IT25" % eid
    st, txt = mese.http_get(LIVE_URL + q, {"Origin": mese.DI, "Referer": mese.DI + "/"}, attempts=1)
    try:
        bm = json.loads(txt)["data"]["getLiveOddsBettingTypeMenu"]["settings"]["bookmakers"]
        return [(b["bookmaker"]["id"], b["bookmaker"]["name"]) for b in bm], txt
    except Exception:
        return [], txt


def games_count(eid):
    st, txt = mese.http_get("%s/x/feed/df_mh_1_%s" % (mese.DI, eid), mese.feed_headers(), attempts=1)
    return len(re.findall(r"HK÷", txt or "")) if st == 200 else None


def telegram(text):
    if not (TOKEN and CHAT):
        return "non configurato"
    try:
        data = urllib.parse.urlencode({"chat_id": CHAT, "text": text}).encode()
        with urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % TOKEN, data, timeout=20) as r:
            return "ok" if r.status == 200 else "HTTP %s" % r.status
    except Exception as e:
        return str(e)


def telegram_chats():
    if not TOKEN:
        return "token assente"
    try:
        with urllib.request.urlopen("https://api.telegram.org/bot%s/getUpdates" % TOKEN, timeout=20) as r:
            obj = json.loads(r.read().decode())
        return sorted({(str(u["message"]["chat"]["id"]), u["message"]["chat"].get("first_name", ""))
                       for u in obj.get("result", []) if u.get("message")})
    except Exception as e:
        return "errore: %s" % e


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    st, html = mese.http_get(mese.DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        mese.SIGN["v"] = m.group(1)
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers())
    recs = [r for r in mese.parse_feed(txt) if r.get("AB") == "2" and "SINGOLARE" in (r.get("_stage") or "").upper()]
    recs.sort(key=lambda r: (0 if (r.get("_stage") or "").startswith(("ATP", "WTA")) else
                             1 if (r.get("_stage") or "").startswith("CHALLENGER") else 2))
    if not recs:
        (OUT / "report.md").write_text("Nessuna partita in corso.\n", encoding="utf-8")
        return
    eids = [r["AA"] for r in recs[:3]]
    names = {r["AA"]: "%s – %s (%s)" % (r.get("AE"), r.get("AF"), (r.get("_stage") or "")[:45]) for r in recs[:3]}
    menu, raw = menu_books(eids[0])
    (OUT / "menu_bookmaker_IT.json").write_text(raw[:50000], encoding="utf-8")
    log("book con quote live (menu IT): %s" % menu)
    books = dict(BOOKS)
    for bid, name in menu:
        books.setdefault(bid, name)
    status = collections.Counter()
    changes = collections.Counter()
    last = {}
    game_t = collections.defaultdict(list)     # eid -> orari dei nuovi game
    odds_t = collections.defaultdict(list)     # eid -> orari dei cambi di quota (qualsiasi book, vincente match)
    last_games = {}
    rows = []
    sent = False
    good = set()      # (book, scope) che hanno risposto almeno una volta
    loop = 0
    t0 = time.time()
    while time.time() - t0 < DURATA * 60:
        lt = time.time()
        full = loop % 10 == 0
        loop += 1
        for eid in eids:
            try:
                g = games_count(eid)
                if g is not None:
                    if eid in last_games and g != last_games[eid]:
                        game_t[eid].append(time.time())
                    last_games[eid] = g
                any_change = False
                for bid, bname in books.items():
                    for sc in SCOPES:
                        if not full and (bid, sc) not in good:
                            continue
                        k, v = live_odds(eid, bid, sc)
                        status[(bname, sc, k)] += 1
                        if k == "ok":
                            good.add((bid, sc))
                        if v is None:
                            continue
                        key = (eid, bid, sc)
                        if last.get(key) != v:
                            if key in last:
                                changes[(bname, sc)] += 1
                                if sc == "FULL_TIME":
                                    any_change = True
                            last[key] = v
                            rows.append({"t": now().isoformat(), "id": eid, "book": bname, "periodo": sc,
                                         "q1": v[0], "q2": v[1], "attive": v[2], "game": g})
                if any_change:
                    odds_t[eid].append(time.time())
            except Exception:
                log("ERRORE " + traceback.format_exc()[-300:])
        if not sent and rows and TOKEN and CHAT:
            r0 = rows[-1]
            res = telegram("Prova tennis live\n%s\n%s: %s / %s" % (names.get(r0["id"], r0["id"]), r0["book"], r0["q1"], r0["q2"]))
            log("telegram: %s" % res)
            sent = True
        time.sleep(max(1, 15 - (time.time() - lt)))
    # ritardo: per ogni nuovo game, primo cambio di quota successivo
    lags = []
    for eid in eids:
        for gt in game_t[eid]:
            nxt = [t for t in odds_t[eid] if t >= gt - 20]
            if nxt:
                lags.append(round(nxt[0] - gt))
    with open(OUT / "quote_live.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    L = ["# Prova live 4 – quote live dei book italiani", "",
         "Partite: " + "; ".join(names[e] for e in eids), "",
         "- Book con quote live secondo il menu (geo IT): %s" % [n for _, n in menu],
         "- Durata %d minuti, ogni 15 secondi; righe registrate (solo cambi): %d" % (DURATA, len(rows)),
         "- Ritardo tra nuovo game nel punto per punto e primo cambio di quota del vincente (secondi, negativo = quota prima): %s" % lags,
         "- Telegram: chat che hanno scritto al bot: %s" % (telegram_chats() if not CHAT else "id già configurato"), "",
         "## Risposte per bookmaker e mercato", "", "| Book | Mercato | ok | vuoto | altro | cambi |", "|---|---|---|---|---|---|"]
    for bname in sorted(set(b for b, _, _ in status)):
        for sc in SCOPES:
            ok = status[(bname, sc, "ok")]
            em = status[(bname, sc, "vuoto")]
            ot = sum(v for (b, s, k), v in status.items() if b == bname and s == sc and k not in ("ok", "vuoto"))
            L.append("| %s | %s | %d | %d | %d | %d |" % (bname, sc, ok, em, ot, changes[(bname, sc)]))
    L += ["", "## Registro", "", "```"] + LOG[-60:] + ["```"]
    (OUT / "report.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()
