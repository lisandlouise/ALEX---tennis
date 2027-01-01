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
import math
import os
import pathlib
import re
import subprocess
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request

import bot_tennis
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
MODEL_P = pathlib.Path("data/reference/modello_live.json")
SLAM_NOMI = ("AUSTRALIAN OPEN", "OPEN DI FRANCIA", "FRENCH OPEN", "ROLAND GARROS", "WIMBLEDON", "US OPEN")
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


ALL_RECS = {}


def live_list():
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers(), attempts=2)
    if st != 200:
        return None
    recs = mese.parse_feed(txt)
    ALL_RECS.clear()
    ALL_RECS.update({r["AA"]: r for r in recs})
    return [r for r in recs if r.get("AB") == "2" and is_main(r.get("_stage"))]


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
    hd = {"Origin": mese.DI, "Referer": mese.DI + "/", "Accept": "application/json", "Cache-Control": "no-cache"}
    # parametro in piu' per non ricevere una copia vecchia dalla cache; se il servizio lo rifiuta, senza
    st, txt = mese.http_get(LIVE_URL + q + "&_=%d" % int(time.time() * 1000), hd, timeout=15, attempts=1)
    if st != 200:
        st, txt = mese.http_get(LIVE_URL + q, hd, timeout=15, attempts=1)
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
    """Legge tutti i book in parallelo (stesso istante) e annota per ciascuno l'ora di lettura e dell'ultimo cambio."""
    out = {}
    with ThreadPoolExecutor(max_workers=len(BOOKS_IT)) as ex:
        res = dict(zip(BOOKS_IT.values(), ex.map(lambda bid: live_odds(m["id"], bid), BOOKS_IT)))
    t = time.time()
    hist = m.setdefault("qstor", {})
    for name, v in res.items():
        if v and v["q1"] and v["q2"]:
            if v["p1"] and m.get("hp") and v["p1"] != m["hp"]:      # ordine dei giocatori invertito
                v["q1"], v["q2"] = v["q2"], v["q1"]
            key = [v["q1"], v["q2"], v["attive"]]
            old = hist.get(name)
            if not old or old[:3] != key:
                hist[name] = key + [t, int(bool(old))]         # [q1, q2, attive, ora del cambio, cambio visto?]
            v["letta"] = round(t)
            v["cambio"] = round(hist[name][3])
            v["cambio_visto"] = hist[name][4]
            out[name] = v
    return out


GRUPPO_CLONI = ["GoldBet", "Lottomatica", "Betflag", "Planetwin"]
MAX_ETA_LETTURA = 30        # secondi
MAX_SCARTO = 0.10           # 10 punti di probabilita' dalla mediana
VALORE_ERRORE = 1.25        # oltre: probabile errore dati


def p_imp(q1, q2):
    return (1 / q1) / (1 / q1 + 1 / q2)


def clean_odds(od, t=None):
    """Quote usabili per la valutazione: attive, lette da <=30 s, una sola per i cloni (la cambiata piu' di recente),
    coerenti con la mediana (entro 10 punti). Ritorna (buone, scartate{book: motivo}, avvisi)."""
    t = t or time.time()
    buone, scart, avvisi = {}, {}, []
    for b, v in (od or {}).items():
        if not v.get("attive"):
            scart[b] = "sospesa"
        elif v.get("letta") is not None and t - v["letta"] > MAX_ETA_LETTURA:
            scart[b] = "vecchia"
        else:
            buone[b] = v
    cl = [b for b in GRUPPO_CLONI if b in buone]
    if len(cl) > 1:
        if len({(buone[b]["q1"], buone[b]["q2"]) for b in cl}) > 1:
            avvisi.append("cloni diversi tra loro: " + ", ".join("%s %.2f/%.2f" % (b, buone[b]["q1"], buone[b]["q2"]) for b in cl))
        keep = max(cl, key=lambda b: (buone[b].get("cambio") or 0, -GRUPPO_CLONI.index(b)))
        for b in cl:
            if b != keep:
                scart[b] = "clone (usata %s)" % keep
                del buone[b]
    if len(buone) >= 2:
        med = median([p_imp(v["q1"], v["q2"]) for v in buone.values()])
        for b in list(buone):
            v = buone[b]
            if abs(p_imp(v["q1"], v["q2"]) - med) > MAX_SCARTO:
                scart[b] = "fuori linea (%d punti dalla mediana)" % round(100 * abs(p_imp(v["q1"], v["q2"]) - med))
                del buone[b]
    return buone, scart, avvisi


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
def load_model():
    try:
        return json.loads(MODEL_P.read_text(encoding="utf-8"))
    except Exception as e:
        log("modello non caricato: %s" % e)
        return None


def load_top():
    """(categoria, slug) diretta dei tornei di livello 1000, Slam o Finals."""
    import csv
    out = set()
    try:
        for r in csv.DictReader(open("data/reference/tournaments.csv", encoding="utf-8")):
            if r["livello"] in ("1000", "Slam", "Finals") and r.get("slug_diretta"):
                out.add((r["categoria_diretta"], r["slug_diretta"]))
    except Exception:
        pass
    return out


MODEL = None
TOP = set()


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def p_pre(m):
    """Probabilita' prematch del giocatore 1: mediana sui book italiani della chiusura senza margine."""
    ps = [(1 / q1) / (1 / q1 + 1 / q2) for q1, q2 in (m.get("pre") or {}).values() if q1 and q2]
    return median(ps)


def best_of_five(m):
    st = (m.get("torneo") or "").upper()
    return st.startswith("ATP") and any(n in st for n in SLAM_NOMI) and "QUALIFIC" not in st


def features(m, s1, game=None):
    """Input del modello dal punto di vista di L (chi ha perso il 1° set). Ritorna (L, x) oppure (None, motivo)."""
    a, b = s1
    L = "1" if a < b else "2"
    p1 = p_pre(m)
    if p1 is None:
        return None, "nessuna quota prematch"
    pl = min(0.97, max(0.03, p1 if L == "1" else 1 - p1))
    gl = min(a, b)
    tb = max(a, b) == 7 and gl == 6
    st = (m.get("torneo") or "").upper()
    parts = [x for x in (m.get("zl") or "").split("/") if x]
    x = {"lg": math.log(pl / (1 - pl)), "s1_3": int(gl == 3), "s1_4": int(gl == 4), "s1_5": int(gl == 5), "s1_TB": int(tb),
         "wta": int(st.startswith("WTA")), "q": int("QUALIFIC" in st),
         "top": int(len(parts) >= 3 and (parts[1], parts[2]) in TOP),
         "clay": int("TERRA" in st), "grass": int("ERBA" in st)}
    if game is not None:
        srv, win = game["serve"], game["vince"]
        x.update({"hold": int(srv == L and win == L), "brk_for": int(srv != L and win == L), "brk_ag": int(srv == L and win != L)})
    return L, x


def predict(name, x):
    mod = (MODEL or {}).get("modelli", {}).get(name)
    if not mod:
        return None
    z = mod["intercetta"] + sum(c * x.get(k, 0) for k, c in mod["coef"].items())
    return 1 / (1 + math.exp(-z))


def evaluate(m, s1, od, game=None):
    """Valutazione per entrambi i giocatori. Ritorna dict (o None con motivo)."""
    if best_of_five(m):
        return {"motivo": "Slam maschile al meglio dei 5: nessuna valutazione"}
    L, x = features(m, s1, game)
    if L is None:
        return {"motivo": x}
    p = predict("match_after_g21" if game is not None else "match_after_s1", x)
    if p is None:
        return {"motivo": "modello non disponibile"}
    prob = {L: p, ("2" if L == "1" else "1"): 1 - p}
    buone, scart, avvisi = clean_odds(od)
    out = {"L": L, "input": x, "p": prob, "migliore": {}, "valore": {}, "scartate": scart, "avvisi": avvisi, "errore": []}
    for side in ("1", "2"):
        best = None
        for bk, v in buone.items():
            q = v["q1"] if side == "1" else v["q2"]
            if q and (best is None or q > best[1]):
                best = (bk, q)
        if best:
            out["migliore"][side] = best
            out["valore"][side] = round(prob[side] * best[1], 3)
    soglia = 1.05
    out["errore"] = [sd for sd, v in out["valore"].items() if v > VALORE_ERRORE]
    out["lato_valore"] = [sd for sd, v in out["valore"].items() if soglia <= v <= VALORE_ERRORE]
    return out


def eta(v, t=None):
    t = t or time.time()
    if not v.get("cambio_visto"):
        return "nessun cambio visto"
    d = int(t - v["cambio"])
    return "cambiata %s fa" % ("%d s" % d if d < 120 else "%d min" % (d // 60))


def odds_line(od, side=None):
    buone, scart, avvisi = clean_odds(od)
    parts = ["%s %.2f/%.2f (%s)" % (b, v["q1"], v["q2"], eta(v)) for b, v in buone.items()]
    nososp = [b for b, r in scart.items() if r != "sospesa"]
    if nososp:
        parts.append("Scartate: " + "; ".join("%s %.2f/%.2f %s" % (b, od[b]["q1"], od[b]["q2"], scart[b]) for b in nososp))
    sosp = [b for b, r in scart.items() if r == "sospesa"]
    if sosp:
        parts.append("Sospese (non usate): " + ", ".join(sosp))
    parts += ["⚠️ " + a for a in avvisi]
    return "\n".join(parts) if parts else "nessuna quota live"


def model_lines(m, ev):
    if not ev or "motivo" in ev:
        return ["", "Modello: %s" % ((ev or {}).get("motivo") or "-")]
    names = {"1": m["g1"], "2": m["g2"]}
    L = []
    for sd in ("1", "2"):
        p = ev["p"][sd]
        line = "%s: %d%% (giusta %.2f)" % (names[sd], round(p * 100), 1 / p)
        if sd in ev["migliore"]:
            bk, q = ev["migliore"][sd]
            line += ", live %.2f %s → %.2f%s" % (q, bk, ev["valore"][sd], " ✅" if sd in ev["lato_valore"] else
                                                 " ⚠️ probabile errore dati" if sd in ev.get("errore", []) else "")
        L.append(line)
    if ev["lato_valore"]:
        head = "✅ VALORE su %s" % " e ".join(names[s] for s in ev["lato_valore"])
    elif ev.get("errore"):
        head = "⚠️ Valore oltre 25%: probabile errore nelle quote, da ignorare"
    else:
        head = "Nessun valore (serve probabilità × quota ≥ 1,05)"
    return ["", "Modello:"] + L + [head]


def message_set1(m, s1, od, server_next, ev):
    g1, g2 = m["g1"], m["g2"]
    a, b = s1
    winner = g1 if a > b else g2
    L = ["🎾 FINE 1° SET", "%s – %s" % (g1, g2), m["torneo"][:70], "",
         "1° set: %d-%d (%s)" % (a, b, winner)]
    if server_next:
        L.append("Al servizio nel 2° set: %s" % (g1 if server_next == "1" else g2))
    p1 = p_pre(m)
    if p1:
        L.append("Prematch (chiusura book IT, senza margine): %s %.2f / %s %.2f" % (g1.split()[0], 1 / p1, g2.split()[0], 1 / (1 - p1)))
    L += model_lines(m, ev)
    L += ["", "Quote live vincente (%s / %s):" % (g1.split()[0], g2.split()[0]), odds_line(od)]
    return "\n".join(L)


def message_game1(m, game, od, ev):
    g1, g2 = m["g1"], m["g2"]
    held = game["serve"] == game["vince"]
    srv = g1 if game["serve"] == "1" else g2
    L = ["🎾 2° SET, 1° GAME", "%s – %s" % (g1, g2),
         "%s %s il servizio (%s-%s)" % (srv, "tiene" if held else "PERDE", game["game_g1"], game["game_g2"])]
    L += model_lines(m, ev)
    L += ["", "Quote live vincente (%s / %s):" % (g1.split()[0], g2.split()[0]), odds_line(od)]
    return "\n".join(L)


def fake_bet(m, momento, s1, od, ev, res):
    """Giocata finta: ogni notifica, anche senza valore (per la validazione)."""
    rec = {"t": now().isoformat(), "id": m["id"], "momento": momento, "partita": "%s – %s" % (m["g1"], m["g2"]),
           "torneo": m["torneo"], "set1": list(s1), "pre_p1": p_pre(m), "pre": m.get("pre"),
           "modello": (MODEL or {}).get("versione"), "telegram": res,
           "live": {b: [v["q1"], v["q2"], int(v["attive"]), v.get("cambio"), v.get("letta")] for b, v in (od or {}).items()}}
    if ev and "motivo" not in ev:
        rec.update({"L": ev["L"], "input": ev["input"], "p1": ev["p"]["1"], "migliore": ev["migliore"],
                    "valore": ev["valore"], "lato_valore": ev["lato_valore"], "errore": ev.get("errore", []),
                    "scartate": ev.get("scartate", {}), "avvisi_quote": ev.get("avvisi", []), "filtro_quote": 1})
    else:
        rec["motivo"] = (ev or {}).get("motivo")
    p = DIR / "giocate_finte.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


def record_result(eid, m):
    r = ALL_RECS.get(eid) or {}
    out = {"t": now().isoformat(), "id": eid, "partita": "%s – %s" % (m["g1"], m["g2"]), "stato": r.get("AB"),
           "vincitore": r.get("AS", ""), "stato_dettaglio": r.get("AC", ""),
           "set": [r.get(k) for k in ("BA", "BB", "BC", "BD", "BE", "BF")]}
    p = DIR / "esiti.jsonl"
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")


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
    for p in ("data/registro", "giocate_tutte.csv"):
        if pathlib.Path(p).exists():
            sh(["git", "add", p])
    if sh(["git", "diff", "--cached", "--quiet"]) == 0:
        return
    sh(["git", "commit", "-q", "-m", "Live tennis"])
    for _ in range(3):
        if sh(["git", "pull", "-q", "--rebase", "origin", "main"]) == 0 and sh(["git", "push", "-q", "origin", "HEAD:main"]) == 0:
            return
        time.sleep(5)


# ------------------------------------------------------------------ ciclo
def rivaluta_vecchie():
    """Una volta sola: le giocate finte registrate prima dei filtri sulle quote vengono ricalcolate con i filtri
    (niente sospese, un solo clone, coerenza con la mediana, valore > 25% = errore dati). Il valore originale resta."""
    p = DIR / "giocate_finte.jsonl"
    if not p.exists():
        return
    rows, n = [], 0
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        if not r.get("filtro_quote") and "p1" in r and r.get("live"):
            od = {b: {"q1": v[0], "q2": v[1], "attive": bool(v[2])} for b, v in r["live"].items() if v[0] and v[1]}
            buone, scart, avvisi = clean_odds(od)
            prob = {"1": r["p1"], "2": 1 - r["p1"]}
            mig, val = {}, {}
            for sd in ("1", "2"):
                c = [(b, v["q1"] if sd == "1" else v["q2"]) for b, v in buone.items()]
                if c:
                    mig[sd] = max(c, key=lambda x: x[1])
                    val[sd] = round(prob[sd] * mig[sd][1], 3)
            r.update({"valore_orig": r.get("valore"), "lato_valore_orig": r.get("lato_valore"), "migliore": mig,
                      "valore": val, "errore": [sd for sd, v in val.items() if v > VALORE_ERRORE],
                      "lato_valore": [sd for sd, v in val.items() if 1.05 <= v <= VALORE_ERRORE],
                      "scartate": scart, "avvisi_quote": avvisi, "filtro_quote": 2,
                      "nota": "ricalcolata con i filtri sulle quote (ora di lettura non disponibile)"})
            n += 1
        rows.append(r)
    if n:
        p.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8")
        log("Giocate finte ricalcolate con i filtri sulle quote: %d" % n)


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
    global MODEL, TOP
    MODEL, TOP = load_model(), load_top()
    log("Modello: %s; tornei top: %d" % ((MODEL or {}).get("versione"), len(TOP)))
    try:
        rivaluta_vecchie()
    except Exception:
        log("ERRORE ricalcolo: " + traceback.format_exc()[-400:])
    log("Avvio: notifiche %s, filtro %s" % ("attive" if (NOTIFY and TOKEN and CHAT) else "spente", "tutti" if TUTTI else "ATP/WTA"))
    last_list = last_save = last_settle = 0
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
                                                "torneo": r.get("_stage", ""), "zl": r.get("_zl", ""), "hp": r.get("JA"), "ap": r.get("JB"),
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
                                if tracked[eid]["eventi"] and tracked[eid].get("notificata"):
                                    record_result(eid, tracked[eid])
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
                        m["s1"] = [a, b]
                        ev = evaluate(m, (a, b), od)
                        res = telegram(message_set1(m, (a, b), od, server_next, ev))
                        m["notificata"] = True
                        fake_bet(m, "fine_set1", (a, b), od, ev, res)
                        append("eventi.jsonl", {"t": now().isoformat(), "id": eid, "evento": "fine_set1", "set1": [a, b],
                                                "serve_dopo": server_next, "pre": m.get("pre"), "live": od, "telegram": res})
                        log("FINE 1° SET %s – %s %d-%d, telegram %s" % (m["g1"], m["g2"], a, b, res))
                # primo game del 2° set
                if len(sets) > 1 and sets[1]["games"] and "game1_set2" not in m["eventi"]:
                    m["eventi"].append("game1_set2")
                    od = all_live_odds(m)
                    g = sets[1]["games"][0]
                    s1g = sets[0]["games"][-1]
                    s1 = tuple(m.get("s1") or (int(s1g["game_g1"] or 0), int(s1g["game_g2"] or 0)))
                    ev = evaluate(m, s1, od, game=g)
                    res = telegram(message_game1(m, g, od, ev))
                    m["notificata"] = True
                    fake_bet(m, "game1_set2", s1, od, ev, res)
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
        # bot: pulsanti, risposte "book quota importo", comandi; esiti ogni 30 minuti; resoconti
        try:
            urgent = bot_tennis.handle_updates(log)
            if time.time() - last_settle > 1800:
                urgent |= bot_tennis.settle(mese, log)
                last_settle = time.time()
            urgent |= bot_tennis.reports(log)
            if urgent:
                save_git()
                last_save = time.time()
        except Exception:
            log("ERRORE bot: " + traceback.format_exc()[-600:])
        tick += 1
        if time.time() - last_save > 1800:
            save_git()
            last_save = time.time()
        time.sleep(max(1, 15 - (time.time() - lt)))
    save_git()
    log("Fine esecuzione")


if __name__ == "__main__":
    main()
