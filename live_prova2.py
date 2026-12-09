#!/usr/bin/env python3
"""Seconda prova live su diretta.it. Due domande:
 A) Da dove prende diretta.it le quote LIVE? (la richiesta usata finora restituisce le quote prematch, ferme)
    -> scarica la pagina di una partita in corso e i suoi file javascript, cerca i codici "_hash" delle richieste
       di quote e li prova sulla partita, registrando quali rispondono e se i valori cambiano durante il gioco.
 B) Qual e' la fonte di punteggio piu' veloce? (il feed del giorno si aggiorna solo ogni ~3 minuti)
    -> per 3 partite in corso legge ogni 15 secondi 5 fonti diverse e registra quando ognuna vede un nuovo game.
Uscita: data/live_prova/AAAAMMGG-HHMM-b/ (report.md + file di dettaglio). Opzioni: DURATA=40 (minuti).
Richiede mese.py.
"""
import collections
import datetime
import json
import os
import pathlib
import re
import time
import traceback

import mese

UTC = datetime.timezone.utc
DURATA = float(os.environ.get("DURATA", "40"))
OUT = pathlib.Path("data/live_prova") / (datetime.datetime.now(UTC).strftime("%Y%m%d-%H%M") + "-b")
LOG = []
mese.PAUSE = 0.2


def now():
    return datetime.datetime.now(UTC)


def log(m):
    line = "[%s] %s" % (now().strftime("%H:%M:%S"), m)
    print(line, flush=True)
    LOG.append(line)


def save(name, text, limit=300000):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text((text or "")[:limit], encoding="utf-8")


def live_matches():
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers())
    recs = mese.parse_feed(txt) if st == 200 else []
    out = [r for r in recs if r.get("AB") == "2" and "SINGOLARE" in (r.get("_stage") or "").upper()]
    # prima quelle con piu' book (ATP/WTA, Challenger), poi le altre
    out.sort(key=lambda r: (0 if (r.get("_stage") or "").startswith(("ATP", "WTA", "CHALLENGER")) else 1))
    return out


# ------------------------------------------------------------------ A) quote live
def discover_hashes(eid):
    found = collections.OrderedDict()
    pages = ["%s/partita/%s/" % (mese.DI, eid), "%s/partita/%s/#/comparazione-quote/" % (mese.DI, eid)]
    scripts = []
    for p in pages[:1]:
        st, html = mese.http_get(p)
        log("pagina partita: HTTP %s, %d caratteri" % (st, len(html or "")))
        save("pagina_partita.html", html)
        for s in re.findall(r'<script[^>]+src="([^"]+)"', html or ""):
            if s.startswith("//"):
                s = "https:" + s
            elif s.startswith("/"):
                s = mese.DI + s
            if s not in scripts:
                scripts.append(s)
        for m in re.finditer(r"_hash=([A-Za-z0-9]{2,10})", html or ""):
            found.setdefault(m.group(1), html[max(0, m.start() - 80):m.end() + 40])
    log("file javascript nella pagina: %d" % len(scripts))
    snippets = []
    for s in scripts[:40]:
        st, js = mese.http_get(s, timeout=60)
        mese.pause()
        if st != 200 or not js:
            continue
        for m in re.finditer(r"_hash=([A-Za-z0-9]{2,10})|[\"']?hash[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{2,10})[\"']", js):
            h = m.group(1) or m.group(2)
            ctx = js[max(0, m.start() - 120):m.end() + 60].replace("\n", " ")
            found.setdefault(h, ctx)
        for m in re.finditer(r"pq_graphql|odds/[a-z_]+|liveOdds|LiveOdds|live_odds|oddsLive", js):
            snippets.append("%s: %s" % (s.rsplit("/", 1)[-1][:40], js[max(0, m.start() - 150):m.end() + 150].replace("\n", " ")))
    save("hash_trovati.json", json.dumps(found, ensure_ascii=False, indent=1))
    save("frammenti_js.txt", "\n\n".join(snippets[:300]))
    return found, len(scripts), len(snippets)


def odds_values(obj):
    """Firma compatta di tutte le quote presenti in una risposta (qualsiasi formato)."""
    vals = []

    def walk(x, path=""):
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("value", "odds", "odd", "price") and isinstance(v, (str, int, float)):
                    vals.append("%s=%s" % (path, v))
                else:
                    walk(v, path + "/" + k)
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, "%s[%d]" % (path, i))
    walk(obj)
    return vals


def try_hash(h, eid):
    url = "%s?_hash=%s&eventId=%s&projectId=400&geoIpCode=IT&geoIpSubdivisionCode=" % (mese.ODDS_URL, h, eid)
    st, txt = mese.http_get(url, {"Origin": mese.DI, "Referer": mese.DI + "/", "Accept": "application/json"}, attempts=1)
    info = {"http": st, "lunghezza": len(txt or "")}
    try:
        obj = json.loads(txt)
        info["chiavi"] = list((obj.get("data") or {}).keys())[:5] if isinstance(obj, dict) else []
        info["errori"] = str(obj.get("errors"))[:200] if isinstance(obj, dict) and obj.get("errors") else ""
        info["n_quote"] = len(odds_values(obj))
        return info, obj, txt
    except Exception:
        return info, None, txt


# ------------------------------------------------------------------ B) velocita' del punteggio
def games_sig_record(r):
    tot = 0
    for k in ("BA", "BB", "BC", "BD", "BE", "BF", "BG", "BH", "BI", "BJ"):
        try:
            tot += int(r.get(k) or 0)
        except ValueError:
            pass
    return "%s|%s|%d" % (r.get("AB"), r.get("AC"), tot)


def score_sources(eid):
    """Firma 'game totali' per diverse fonti. None se la fonte non risponde."""
    out = {}
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers(), attempts=1)
    recs = {r["AA"]: r for r in mese.parse_feed(txt)} if st == 200 else {}
    out["feed_giorno"] = games_sig_record(recs[eid]) if eid in recs else None
    for name, feed in (("dc", "dc_1_%s" % eid), ("df_sui", "df_sui_1_%s" % eid), ("df_mh", "df_mh_1_%s" % eid)):
        st, txt = mese.http_get("%s/x/feed/%s" % (mese.DI, feed), mese.feed_headers(), attempts=1)
        if st != 200 or not txt:
            out[name] = None
            continue
        if name == "df_mh":
            out[name] = "games=%d" % len(re.findall(r"HK÷", txt))
        else:
            pairs = dict(p.split("÷", 1) for c in re.split(r"\\?~", txt) for p in c.split("¬") if "÷" in p)
            out[name] = games_sig_record(pairs) + "|" + str(len(txt))
    st, txt = mese.http_get("%s/x/feed/r_2_1" % mese.DI, mese.feed_headers(), attempts=1)
    out["r_2_1"] = None
    if st == 200 and eid in (txt or ""):
        recs = {r["AA"]: r for r in mese.parse_feed(txt)}
        out["r_2_1"] = games_sig_record(recs[eid]) if eid in recs else "presente"
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    st, html = mese.http_get(mese.DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        mese.SIGN["v"] = m.group(1)
    live = live_matches()
    log("partite in corso: %d" % len(live))
    if not live:
        save("report.md", "# Prova live 2\n\nNessuna partita in corso: rilanciare quando ci sono partite.\n")
        return
    eids = [r["AA"] for r in live[:3]]
    names = {r["AA"]: "%s – %s (%s)" % (r.get("AE"), r.get("AF"), (r.get("_stage") or "")[:40]) for r in live[:3]}
    # A) codici delle richieste di quote
    found, n_js, n_snip = {}, 0, 0
    try:
        found, n_js, n_snip = discover_hashes(eids[0])
    except Exception:
        log("ERRORE ricerca: " + traceback.format_exc()[-500:])
    cands = list(found.keys()) + [h for h in ("oce", "ocl", "olo", "ol", "olc", "oel", "lo", "ocb", "oc", "od", "ocel", "lco") if h not in found]
    hash_res = {}
    good = []
    for h in cands[:40]:
        info, obj, txt = try_hash(h, eids[0])
        hash_res[h] = info
        if obj is not None and info.get("n_quote"):
            good.append(h)
            save("risposta_%s.json" % h, txt, 200000)
        mese.pause()
    log("hash con quote: %s" % good)
    # B) + quote nel tempo
    t0 = time.time()
    changes = collections.defaultdict(list)     # (eid, fonte) -> [(t, firma)]
    odds_ch = collections.Counter()              # (hash) -> numero cambi
    last_odds = {}
    while time.time() - t0 < DURATA * 60:
        lt = time.time()
        for eid in eids:
            try:
                srcs = score_sources(eid)
                for k, v in srcs.items():
                    hist = changes[(eid, k)]
                    if v is not None and (not hist or hist[-1][1] != v):
                        hist.append((now().isoformat()[11:19], v))
            except Exception:
                log("ERRORE punteggio: " + traceback.format_exc()[-300:])
        if int((lt - t0) / 15) % 2 == 0:
            for h in good:
                for eid in eids:
                    info, obj, txt = try_hash(h, eid)
                    sig = "|".join(odds_values(obj)) if obj is not None else ""
                    key = (h, eid)
                    if key in last_odds and sig and sig != last_odds[key]:
                        odds_ch[h] += 1
                    if sig:
                        last_odds[key] = sig
        time.sleep(max(1, 15 - (time.time() - lt)))
    # report
    L = ["# Prova live 2 – %s" % OUT.name, "",
         "## A) Quote live", "",
         "- File javascript letti: %d; frammenti con parole chiave quote: %d" % (n_js, n_snip),
         "- Codici trovati nella pagina/js: %s" % list(found.keys())[:40],
         "- Codici che rispondono con quote: %s" % good,
         "- **Cambi delle quote durante il gioco, per codice** (3 partite, ogni 30 s): %s" % (dict(odds_ch) or "nessuno"), "",
         "Risposte per codice:", ""]
    L += ["- %s: %s" % (h, json.dumps(v, ensure_ascii=False)) for h, v in hash_res.items()]
    L += ["", "## B) Velocità del punteggio (orario in cui ogni fonte vede un cambio)", ""]
    for eid in eids:
        L += ["### %s" % names[eid], ""]
        for k in ("feed_giorno", "r_2_1", "dc", "df_sui", "df_mh"):
            h = changes.get((eid, k), [])
            L.append("- %s (%d cambi): %s" % (k, len(h), ", ".join("%s %s" % x for x in h[:25])))
        L.append("")
    L += ["## Registro", "", "```"] + LOG[-80:] + ["```"]
    save("report.md", "\n".join(L))


if __name__ == "__main__":
    main()
