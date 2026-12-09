#!/usr/bin/env python3
"""Fase 0 - verifica delle fonti per il progetto tennis (Alex-tennis).

Tre controlli, su un campione di partite ATP/WTA di novembre 2026:
  1. diretta.it tennis: bookmaker, mercati, apertura/chiusura, orari, storico, statistiche, punto per punto
  2. TennisExplorer: movimenti delle quote con orario (anche quelli intermedi?), mercati, fuso orario
  3. Sackmann (tennis_atp, tennis_wta): ultimo aggiornamento e ultima partita per anno

Uscita in data/reports/fase0/:
  report.md        report leggibile per la chat di analisi
  fase0.json       tutti i numeri in forma strutturata
  raw/             pagine e risposte grezze di esempio (per scrivere i collector veri)

Solo libreria standard. Pausa fra le richieste. Ogni parte e' indipendente:
se una fonte non risponde, le altre vengono comunque verificate e il report viene scritto.
"""
import collections
import datetime
import gzip
import json
import os
import pathlib
import random
import re
import sys
import time
import traceback
import urllib.error
import urllib.request

OUT = pathlib.Path("data/reports/fase0")
RAW = OUT / "raw"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
PAUSE = float(os.environ.get("PAUSA", "1.2"))
NOV_START = datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc)
NOV_END = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
SAMPLE_PER_TOUR = int(os.environ.get("CAMPIONE", "15"))   # partite per circuito (ATP, WTA)
MAX_PER_TOURNAMENT = 5
LOG = []
EXCLUDE_WORDS = ("challenger", "itf", "futures", "utr", "125", "exhibition", "esibiz",
                 "showdown", "teamtennis", "team-tennis", "next-gen", "nextgen", "doppio",
                 "doubles", "double", "davis", "bjk", "billie", "united-cup", "hopman", "laver")


def log(msg):
    print(msg, flush=True)
    LOG.append(str(msg))


def http_get(url, headers=None, timeout=60, attempts=3, binary=False):
    h = {"User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9,en;q=0.8", "Accept": "*/*"}
    if headers:
        h.update(headers)
    last = (None, "")
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                if binary:
                    return r.status, data
                cs = r.headers.get_content_charset() or "utf-8"
                return r.status, data.decode(cs, "replace")
        except urllib.error.HTTPError as e:
            last = (e.code, "")
            if e.code in (429, 500, 502, 503, 504) and i < attempts - 1:
                time.sleep(3 * (i + 1) ** 2)
                continue
            break
        except Exception as e:
            last = (None, "%s: %s" % (type(e).__name__, e))
            if i < attempts - 1:
                time.sleep(3 * (i + 1))
    return last


def pause():
    time.sleep(PAUSE + random.random() * 0.6)


def save_raw(name, text, limit=400000):
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / name).write_text((text or "")[:limit], encoding="utf-8")


def pct(a, b):
    return "%d%%" % round(100.0 * a / b) if b else "-"


# =====================================================================
# 1. SACKMANN
# =====================================================================
def gh_headers():
    h = {"Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        h["Authorization"] = "Bearer " + tok
    return h


def check_sackmann():
    res = {}
    for repo, prefix, extra in (("tennis_atp", "atp_matches_", ("qual_chall_",)),
                                ("tennis_wta", "wta_matches_", ("qual_itf_",))):
        r = {"repo": repo, "files": {}}
        st, txt = http_get("https://api.github.com/repos/JeffSackmann/%s/commits?per_page=3" % repo, gh_headers())
        if st == 200:
            try:
                cm = json.loads(txt)
                r["ultimi_commit"] = [{"data": c["commit"]["author"]["date"],
                                       "messaggio": c["commit"]["message"][:120]} for c in cm]
            except Exception as e:
                r["errore_commit"] = str(e)
        else:
            r["errore_commit"] = "HTTP %s" % st
        pause()
        st, txt = http_get("https://api.github.com/repos/JeffSackmann/%s/contents/" % repo, gh_headers())
        names = []
        if st == 200:
            try:
                names = [f["name"] for f in json.loads(txt)]
            except Exception:
                pass
        r["n_file"] = len(names)
        years = sorted({int(m.group(1)) for n in names for m in [re.search(r"_(\d{4})\.csv$", n)] if m})
        r["anni_presenti"] = [y for y in years if y >= 2020]
        for year in range(2022, 2027):
            for kind in ("",) + extra:
                fname = "%s%s%d.csv" % (prefix, kind, year)
                if fname not in names:
                    r["files"][fname] = {"presente": False}
                    continue
                info = {"presente": True}
                st, txt = http_get("https://api.github.com/repos/JeffSackmann/%s/commits?path=%s&per_page=1"
                                   % (repo, fname), gh_headers())
                if st == 200:
                    try:
                        info["ultimo_commit_file"] = json.loads(txt)[0]["commit"]["author"]["date"]
                    except Exception:
                        pass
                pause()
                st, txt = http_get("https://raw.githubusercontent.com/JeffSackmann/%s/master/%s" % (repo, fname))
                if st == 200 and txt:
                    lines = txt.splitlines()
                    head = lines[0].split(",")
                    rows = [l.split(",") for l in lines[1:] if l.strip()]
                    info["righe"] = len(rows)
                    try:
                        di, ti, ai = head.index("tourney_date"), head.index("tourney_name"), head.index("w_ace")
                        lv = head.index("tourney_level") if "tourney_level" in head else None
                        dates = [(x[di], x[ti]) for x in rows if len(x) > di]
                        if dates:
                            mx = max(d for d, _ in dates)
                            info["ultima_data_torneo"] = mx
                            info["ultimi_tornei"] = sorted({t for d, t in dates if d == mx})[:5]
                            info["prima_data_torneo"] = min(d for d, _ in dates)
                        info["con_statistiche"] = pct(sum(1 for x in rows if len(x) > ai and x[ai] != ""), len(rows))
                        if lv is not None:
                            info["livelli"] = dict(collections.Counter(x[lv] for x in rows if len(x) > lv))
                    except ValueError:
                        info["colonne"] = head[:12]
                else:
                    info["errore_download"] = "HTTP %s" % st
                r["files"][fname] = info
                pause()
        res[repo] = r
        log("Sackmann %s: %d file, anni %s" % (repo, len(names), r["anni_presenti"]))
    return res


# =====================================================================
# 2. TENNISEXPLORER
# =====================================================================
TE = "https://www.tennisexplorer.com"
TS_RE = re.compile(r"(\d{2})\.(\d{2})\.\s*(\d{2}):(\d{2})")
TAG_RE = re.compile(r"<[^>]+>")


def strip(html):
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", html or "")).strip()


def te_results(tour, day):
    url = "%s/results/?type=%s-single&year=%d&month=%d&day=%d" % (TE, tour, day.year, day.month, day.day)
    st, html = http_get(url)
    if st != 200:
        return st, [], html
    tokens = re.finditer(r'href="(/[a-z0-9-]+/\d{4}/(?:atp|wta)-(?:men|women)/)"[^>]*>([^<]*)<'
                         r'|href="/match-detail/\?id=(\d+)"', html)
    cur, cur_name, out, seen = None, None, [], set()
    for m in tokens:
        if m.group(1):
            cur, cur_name = m.group(1), strip(m.group(2))
        elif m.group(3) and m.group(3) not in seen:
            seen.add(m.group(3))
            out.append({"id": m.group(3), "torneo_url": cur, "torneo": cur_name, "giorno": day.isoformat()})
    return st, out, html


def main_tour(t_url):
    u = (t_url or "").lower()
    return bool(u) and not any(w in u for w in EXCLUDE_WORDS)


def top_level(html, tag):
    """Contenuto dei tag <tag> di primo livello (le tabelle annidate restano dentro la cella)."""
    out, depth, start = [], 0, None
    for m in re.finditer(r"<(/?)%s(?=[\s>])[^>]*>" % tag, html or "", re.I):
        if not m.group(1):
            if depth == 0:
                start = m.end()
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                out.append(html[start:m.start()])
    return out


def te_analyse_match(html):
    """Analisi euristica della pagina partita: mercati, bookmaker, orari per ogni cella di quota."""
    res = {"mercati": {}, "bookmaker": set(), "celle": 0, "orari_per_cella": collections.Counter(),
           "celle_con_movimenti_intermedi": 0, "esempio_cella_ricca": None}
    menus = dict(re.findall(r'id="oddsMenu-(\d+)"[^>]*>\s*(?:<[^>]+>\s*)*([^<]{2,60})<', html))
    sections = re.split(r'(?=<div[^>]+id="oddsMenu-\d+-data")', html)
    for sec in sections[1:]:
        mid = re.match(r'<div[^>]+id="oddsMenu-(\d+)-data"', sec).group(1)
        name = strip(menus.get(mid, "menu-" + mid))
        sec = sec[:600000]
        rows = top_level(sec, "tr")
        nrows, books = 0, set()
        for row in rows:
            cells = top_level(row, "td")
            if len(cells) < 2:
                continue
            book = strip(cells[0])[:30]
            prices = 0
            for c in cells[1:]:
                txt = strip(c)
                if not re.search(r"\b\d{1,3}\.\d{2}\b", txt):
                    continue
                prices += 1
                n_ts = len(set(TS_RE.findall(c)))
                res["celle"] += 1
                res["orari_per_cella"][n_ts] += 1
                if n_ts > 2:
                    res["celle_con_movimenti_intermedi"] += 1
                    if res["esempio_cella_ricca"] is None:
                        res["esempio_cella_ricca"] = {"mercato": name, "bookmaker": book, "testo": txt[:500]}
            if prices:
                nrows += 1
                if book and not re.match(r"^[\d.+\-\s]+$", book):
                    books.add(book)
        res["mercati"][name] = {"righe_quote": nrows, "bookmaker": len(books)}
        res["bookmaker"] |= books
    return res


def te_timezone(html):
    out = {}
    m = re.search(r"GMT\s*[+-]\s*\d{1,2}", html or "")
    out["etichetta_pagina"] = m.group(0) if m else None
    sel = re.search(r'<select[^>]*(?:timezone|time-zone|tz|gmt)[^>]*>(.*?)</select>', html or "", re.I | re.S)
    if sel:
        out["selettore_fuso"] = strip(sel.group(0))[:300]
        out["selettore_html"] = sel.group(0)[:600]
    for m in re.finditer(r'href="([^"]*(?:timezone|tz=|gmt)[^"]*)"', html or "", re.I):
        out.setdefault("link_fuso", []).append(m.group(1))
        if len(out["link_fuso"]) > 5:
            break
    return out


def check_te():
    res = {"giorni": [], "tornei": collections.Counter(), "campione": [], "errori": []}
    days = [datetime.date(2026, 11, d) for d in (3, 5, 10, 12, 17, 19, 24, 26)]
    picked = {"atp": [], "wta": []}
    per_t = collections.Counter()
    first_results_saved = False
    for day in days:
        for tour in ("atp", "wta"):
            st, matches, html = te_results(tour, day)
            res["giorni"].append({"giorno": day.isoformat(), "circuito": tour, "http": st, "partite": len(matches)})
            if st != 200:
                res["errori"].append("risultati %s %s: HTTP %s" % (tour, day, st))
                pause()
                continue
            if not first_results_saved and matches:
                save_raw("te_risultati_esempio.html", html)
                res["fuso"] = te_timezone(html)
                first_results_saved = True
            for m in matches:
                res["tornei"]["%s|%s|%s" % (tour, m["torneo_url"], "principale" if main_tour(m["torneo_url"]) else "escluso")] += 1
                if (main_tour(m["torneo_url"]) and len(picked[tour]) < SAMPLE_PER_TOUR
                        and per_t[m["torneo_url"]] < MAX_PER_TOURNAMENT):
                    picked[tour].append(dict(m, circuito=tour))
                    per_t[m["torneo_url"]] += 1
            pause()
    log("TennisExplorer: campione ATP %d, WTA %d" % (len(picked["atp"]), len(picked["wta"])))
    agg_books = collections.Counter()
    agg_markets = collections.Counter()
    agg_ts = collections.Counter()
    n_rich = 0
    saved = 0
    for m in picked["atp"] + picked["wta"]:
        st, html = http_get("%s/match-detail/?id=%s" % (TE, m["id"]))
        if st != 200:
            res["errori"].append("partita %s: HTTP %s" % (m["id"], st))
            pause()
            continue
        if saved < 3:
            save_raw("te_partita_%s.html" % m["id"], html)
            saved += 1
        a = te_analyse_match(html)
        title = re.search(r"<title>(.*?)</title>", html, re.S)
        row = {"id": m["id"], "circuito": m["circuito"], "torneo": m["torneo"], "giorno": m["giorno"],
               "titolo": strip(title.group(1))[:120] if title else "",
               "bookmaker": sorted(a["bookmaker"]), "mercati": a["mercati"], "celle_quota": a["celle"],
               "orari_per_cella": dict(a["orari_per_cella"]),
               "celle_con_movimenti_intermedi": a["celle_con_movimenti_intermedi"],
               "esempio_cella_ricca": a["esempio_cella_ricca"],
               "pinnacle": any("pinnacle" in b.lower() for b in a["bookmaker"])}
        res["campione"].append(row)
        for b in a["bookmaker"]:
            agg_books[b] += 1
        for k in a["mercati"]:
            agg_markets[k] += 1
        agg_ts.update(a["orari_per_cella"])
        n_rich += 1 if a["celle_con_movimenti_intermedi"] else 0
        if "fuso" not in res:
            res["fuso"] = te_timezone(html)
        pause()
    n = len(res["campione"])
    res["sintesi"] = {"partite_analizzate": n,
                      "bookmaker_copertura": {b: pct(c, n) for b, c in agg_books.most_common()},
                      "mercati_copertura": {k: pct(c, n) for k, c in agg_markets.most_common()},
                      "distribuzione_orari_per_cella": dict(sorted(agg_ts.items())),
                      "partite_con_movimenti_intermedi": "%d su %d" % (n_rich, n)}
    res["tornei"] = dict(res["tornei"])
    return res


# =====================================================================
# 3. DIRETTA.IT
# =====================================================================
DI = "https://www.diretta.it"
ODDS_URL = "https://global.ds.lsapp.eu/odds/pq_graphql"
SIGN = {"v": "SW9D1eZo"}
SAVED = {}


def feed_headers():
    return {"x-fsign": SIGN["v"], "Referer": DI + "/", "Origin": DI}


def parse_feed(text):
    recs, stage = [], None
    for chunk in re.split(r"\\?~", text or ""):
        if chunk.startswith("ZA÷"):
            stage = chunk[3:].split("¬", 1)[0]
        elif chunk.startswith("AA÷"):
            parts = chunk.split("¬")
            f = {"AA": parts[0][3:]}
            for p in parts[1:]:
                if "÷" in p:
                    k, v = p.split("÷", 1)
                    f.setdefault(k, v)
            f["_stage"] = stage
            recs.append(f)
    return recs


def feed_pairs(text):
    """Tutte le coppie chiave÷valore di un feed, in ordine (per statistiche e punto per punto)."""
    out = []
    for chunk in re.split(r"\\?~", text or ""):
        for p in chunk.split("¬"):
            if "÷" in p:
                k, v = p.split("÷", 1)
                out.append((k, v))
    return out


def di_categories():
    """Link ai tornei ATP e WTA singolare trovati nelle pagine di diretta.it."""
    cats = {}
    pages = ["/tennis/", "/tennis/atp-singolare/", "/tennis/wta-singolare/"]
    for p in pages:
        st, html = http_get(DI + p)
        if st == 200:
            m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html)
            if m:
                SIGN["v"] = m.group(1)
            for cat, slug in re.findall(r'href="/tennis/((?:atp|wta)-singolare)/([a-z0-9-]+)/"', html):
                cats.setdefault(cat, [])
                if slug not in cats[cat]:
                    cats[cat].append(slug)
            if p == "/tennis/":
                save_raw("diretta_tennis_home.html", html, 200000)
        else:
            log("diretta.it %s: HTTP %s" % (p, st))
        pause()
    return cats


def di_tournament_matches(cat, slug, suffix="risultati"):
    st, html = http_get("%s/tennis/%s/%s/%s/" % (DI, cat, slug, suffix))
    if st != 200:
        return st, []
    recs = parse_feed(html)
    if not SAVED.get("torneo"):
        SAVED["torneo"] = True
        save_raw("diretta_torneo_%s.html" % slug, html, 300000)
    if not recs:
        log("diretta.it %s/%s/%s: pagina senza partite riconoscibili" % (cat, slug, suffix))
    return st, recs


def ts_of(rec):
    try:
        return datetime.datetime.fromtimestamp(int(rec.get("AD")), datetime.timezone.utc)
    except Exception:
        return None


def di_odds(event_id):
    q = "?_hash=oce&eventId=%s&projectId=400&geoIpCode=IT&geoIpSubdivisionCode=" % event_id
    st, txt = http_get(ODDS_URL + q, {"Origin": DI, "Referer": DI + "/", "Accept": "application/json"})
    if st != 200:
        return st, None, txt
    try:
        return st, json.loads(txt), txt
    except Exception:
        return st, None, txt


def di_analyse_odds(obj):
    fo = ((obj or {}).get("data") or {}).get("findOddsByEventId")
    if not isinstance(fo, dict):
        return None
    names = {}
    for b in ((fo.get("settings") or {}).get("bookmakers") or []):
        bm = b.get("bookmaker") or {}
        if bm.get("id") is not None:
            names[str(bm["id"])] = str(bm.get("name") or "")
    out = {"bookmaker": {}, "chiavi_voce": set(), "chiavi_quota": set(), "con_apertura": 0, "quote": 0}
    for o in fo.get("odds") or []:
        bid = str(o.get("bookmakerId"))
        bname = names.get(bid, bid)
        key = "%s/%s" % (o.get("bettingType"), o.get("bettingScope"))
        b = out["bookmaker"].setdefault(bname, {})
        mk = b.setdefault(key, {"linee": set(), "quote": 0})
        out["chiavi_voce"] |= set(o.keys())
        for it in o.get("odds") or []:
            out["chiavi_quota"] |= set(it.keys())
            mk["quote"] += 1
            out["quote"] += 1
            if it.get("opening") not in (None, "", 0):
                out["con_apertura"] += 1
            h = it.get("handicap")
            hv = h.get("value") if isinstance(h, dict) else h
            if hv not in (None, ""):
                mk["linee"].add(str(hv))
    return out


def di_check_match(rec, save_prefix=None):
    eid = rec["AA"]
    row = {"id": eid, "torneo": rec.get("_stage"), "data_utc": ts_of(rec).isoformat() if ts_of(rec) else None,
           "giocatori": "%s - %s" % (rec.get("AE"), rec.get("AF")), "stato": rec.get("AB"),
           "campi_record": sorted(k for k in rec if not k.startswith("_"))}
    st, obj, txt = di_odds(eid)
    row["quote_http"] = st
    a = di_analyse_odds(obj) if obj else None
    if a:
        row["quote"] = {b: {k: {"linee": sorted(v["linee"], key=lambda s: float(s) if re.match(r"^-?\d+(\.\d+)?$", s) else 0),
                                "quote": v["quote"]} for k, v in mk.items()} for b, mk in a["bookmaker"].items()}
        row["quote_con_apertura"] = pct(a["con_apertura"], a["quote"])
        row["_chiavi_voce"] = sorted(a["chiavi_voce"])
        row["_chiavi_quota"] = sorted(a["chiavi_quota"])
    if save_prefix:
        save_raw("%s_quote.json" % save_prefix, txt, 300000)
    pause()
    for name, feed in (("statistiche", "df_st_1_%s" % eid), ("punto_per_punto", "df_mh_1_%s" % eid),
                       ("riepilogo", "df_sui_1_%s" % eid)):
        st, txt = http_get("%s/x/feed/%s" % (DI, feed), feed_headers())
        info = {"http": st, "lunghezza": len(txt or "")}
        if st == 200 and txt:
            pairs = feed_pairs(txt)
            keys = collections.Counter(k for k, _ in pairs)
            info["chiavi"] = dict(keys.most_common(25))
            if name == "statistiche":
                info["voci"] = sorted({v for k, v in pairs if k == "SG"})[:60]
                info["sezioni"] = sorted({v for k, v in pairs if k == "SE"})[:10]
            if save_prefix:
                save_raw("%s_%s.txt" % (save_prefix, name), txt, 60000)
        row[name] = info
        pause()
    return row


def check_diretta():
    res = {"tornei_trovati": {}, "campione": [], "storico": [], "errori": []}
    cats = di_categories()
    res["tornei_trovati"] = {k: len(v) for k, v in cats.items()}
    res["feed_sign"] = SIGN["v"]
    if not cats:
        res["errori"].append("nessun link a tornei ATP/WTA trovato nelle pagine tennis (vedi raw/diretta_tennis_home.html)")
    log("diretta.it: categorie %s" % res["tornei_trovati"])
    picked = {"atp-singolare": [], "wta-singolare": []}
    with_nov = {"atp-singolare": [], "wta-singolare": []}
    tried = 0
    for cat in ("atp-singolare", "wta-singolare"):
        for slug in cats.get(cat, [])[:70]:
            if len(picked[cat]) >= SAMPLE_PER_TOUR:
                break
            if any(w in slug for w in EXCLUDE_WORDS):
                continue
            st, recs = di_tournament_matches(cat, slug)
            tried += 1
            pause()
            if st != 200:
                res["errori"].append("%s/%s: HTTP %s" % (cat, slug, st))
                continue
            nov = [r for r in recs if ts_of(r) and NOV_START <= ts_of(r) < NOV_END and r.get("AB") == "3"]
            if nov:
                with_nov[cat].append(slug)
            for r in nov[:MAX_PER_TOURNAMENT]:
                if len(picked[cat]) < SAMPLE_PER_TOUR:
                    picked[cat].append(r)
    res["tornei_provati"] = tried
    res["tornei_con_partite_novembre"] = with_nov
    log("diretta.it: campione ATP %d, WTA %d" % (len(picked["atp-singolare"]), len(picked["wta-singolare"])))
    i = 0
    for cat in picked:
        for r in picked[cat]:
            try:
                row = di_check_match(r, save_prefix=("diretta_%s" % r["AA"]) if i < 2 else None)
                row["circuito"] = cat
                res["campione"].append(row)
            except Exception as e:
                res["errori"].append("partita %s: %s" % (r.get("AA"), e))
            i += 1
    # storico: edizioni passate dello stesso torneo (archivio)
    for cat in ("atp-singolare", "wta-singolare"):
        for slug in (with_nov[cat] or cats.get(cat, []))[:2]:
            st, html = http_get("%s/tennis/%s/%s/archivio/" % (DI, cat, slug))
            pause()
            if st != 200:
                res["errori"].append("archivio %s/%s: HTTP %s" % (cat, slug, st))
                continue
            eds = sorted(set(re.findall(r'href="/tennis/%s/(%s-(\d{4}))/"' % (cat, re.escape(slug)), html)),
                         key=lambda x: x[1])
            res["storico"].append({"torneo": "%s/%s" % (cat, slug), "edizioni_in_archivio": [y for _, y in eds]})
            for ed_slug, year in eds:
                if year not in ("2016", "2019", "2022", "2024"):
                    continue
                st, recs = di_tournament_matches(cat, ed_slug)
                pause()
                fin = [r for r in recs if r.get("AB") == "3"]
                ent = {"torneo": "%s/%s" % (cat, ed_slug), "anno": year, "http": st, "partite": len(fin), "prove": []}
                for r in fin[:2]:
                    try:
                        row = di_check_match(r)
                        ent["prove"].append({"id": row["id"], "bookmaker_con_quote": sorted((row.get("quote") or {}).keys()),
                                             "statistiche": row["statistiche"].get("lunghezza", 0) > 200,
                                             "punto_per_punto": row["punto_per_punto"].get("lunghezza", 0) > 200})
                    except Exception as e:
                        ent["prove"].append({"errore": str(e)})
                res["storico"].append(ent)
    # sintesi
    n = len(res["campione"])
    books = collections.Counter()
    mk = collections.Counter()
    for row in res["campione"]:
        for b, markets in (row.get("quote") or {}).items():
            books[b] += 1
            for k in markets:
                mk["%s | %s" % (b, k)] += 1
    res["sintesi"] = {
        "partite_analizzate": n,
        "bookmaker_copertura": {b: pct(c, n) for b, c in books.most_common()},
        "mercati_per_bookmaker": {k: pct(c, n) for k, c in sorted(mk.items())},
        "statistiche_presenti": pct(sum(1 for r in res["campione"] if r.get("statistiche", {}).get("lunghezza", 0) > 200), n),
        "punto_per_punto_presente": pct(sum(1 for r in res["campione"] if r.get("punto_per_punto", {}).get("lunghezza", 0) > 200), n),
        "voci_statistiche": sorted({v for r in res["campione"] for v in r.get("statistiche", {}).get("voci", [])}),
        "chiavi_quota": sorted({v for r in res["campione"] for v in r.get("_chiavi_quota", [])}),
    }
    return res


# =====================================================================
# REPORT
# =====================================================================
def md_report(data):
    L = ["# Fase 0 – verifica fonti tennis", "",
         "Eseguito: %s UTC" % datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M"), ""]
    d = data.get("diretta") or {}
    L += ["## 1. diretta.it tennis", ""]
    if "errore" in d:
        L += ["ERRORE: %s" % d["errore"], ""]
    else:
        s = d.get("sintesi", {})
        L += ["- Tornei trovati: %s; provati: %s" % (d.get("tornei_trovati"), d.get("tornei_provati")),
              "- Partite di novembre analizzate: %s" % s.get("partite_analizzate"),
              "- Statistiche partita presenti: %s" % s.get("statistiche_presenti"),
              "- Punto per punto presente: %s" % s.get("punto_per_punto_presente"),
              "- Campi di ogni quota: %s" % ", ".join(s.get("chiavi_quota", [])), "",
              "**Bookmaker (% partite con quote)**", ""]
        L += ["- %s: %s" % (b, p) for b, p in s.get("bookmaker_copertura", {}).items()]
        L += ["", "**Mercati per bookmaker (% partite)**", ""]
        L += ["- %s: %s" % (k, p) for k, p in s.get("mercati_per_bookmaker", {}).items()]
        L += ["", "**Voci statistiche trovate**: %s" % ", ".join(s.get("voci_statistiche", [])), "",
              "**Storico (edizioni passate)**", ""]
        for e in d.get("storico", []):
            L.append("- %s" % json.dumps(e, ensure_ascii=False))
        if d.get("errori"):
            L += ["", "Errori: %d (primi 10)" % len(d["errori"])] + ["- %s" % e for e in d["errori"][:10]]
    L.append("")
    t = data.get("tennisexplorer") or {}
    L += ["## 2. TennisExplorer", ""]
    if "errore" in t:
        L += ["ERRORE: %s" % t["errore"], ""]
    else:
        s = t.get("sintesi", {})
        L += ["- Partite analizzate: %s" % s.get("partite_analizzate"),
              "- Partite con movimenti intermedi (più di 2 orari in una cella): %s" % s.get("partite_con_movimenti_intermedi"),
              "- Orari per cella di quota (numero orari: quante celle): %s" % s.get("distribuzione_orari_per_cella"),
              "- Fuso orario: %s" % json.dumps(t.get("fuso"), ensure_ascii=False)[:400], "",
              "**Bookmaker (% partite)**", ""]
        L += ["- %s: %s" % (b, p) for b, p in s.get("bookmaker_copertura", {}).items()]
        L += ["", "**Mercati (% partite)**", ""]
        L += ["- %s: %s" % (b, p) for b, p in s.get("mercati_copertura", {}).items()]
        ex = next((r["esempio_cella_ricca"] for r in t.get("campione", []) if r.get("esempio_cella_ricca")), None)
        L += ["", "Esempio di cella con più movimenti: %s" % json.dumps(ex, ensure_ascii=False)]
        if t.get("errori"):
            L += ["", "Errori: %d (primi 10)" % len(t["errori"])] + ["- %s" % e for e in t["errori"][:10]]
    L.append("")
    k = data.get("sackmann") or {}
    L += ["## 3. Sackmann", ""]
    if "errore" in k:
        L += ["ERRORE: %s" % k["errore"], ""]
    else:
        for repo, r in k.items():
            L += ["**%s** – ultimi commit: %s" % (repo, json.dumps(r.get("ultimi_commit") or r.get("errore_commit"), ensure_ascii=False)), ""]
            for f, info in r.get("files", {}).items():
                if not info.get("presente"):
                    L.append("- %s: assente" % f)
                else:
                    L.append("- %s: %s righe, dal %s al %s (%s), statistiche %s, file aggiornato %s" % (
                        f, info.get("righe"), info.get("prima_data_torneo"), info.get("ultima_data_torneo"),
                        ", ".join(info.get("ultimi_tornei", [])), info.get("con_statistiche"), info.get("ultimo_commit_file")))
            L.append("")
    L += ["## Registro esecuzione", "", "```"] + LOG[-60:] + ["```", ""]
    return "\n".join(L)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    only = set((os.environ.get("SOLO") or "sackmann,tennisexplorer,diretta").split(","))
    data = {}
    for name, fn in (("sackmann", check_sackmann), ("tennisexplorer", check_te), ("diretta", check_diretta)):
        if name not in only:
            continue
        log("== %s" % name)
        try:
            data[name] = fn()
        except Exception as e:
            traceback.print_exc()
            data[name] = {"errore": "%s: %s" % (type(e).__name__, e)}
        # salvataggio progressivo: se una parte si blocca, quelle gia' fatte restano
        (OUT / "fase0.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, default=list), encoding="utf-8")
        (OUT / "report.md").write_text(md_report(data), encoding="utf-8")
    log("Fatto.")
    (OUT / "report.md").write_text(md_report(data), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
