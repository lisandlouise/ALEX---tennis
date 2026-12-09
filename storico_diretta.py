#!/usr/bin/env python3
"""Profondita' dello storico diretta.it tennis (quote italiane, statistiche, punto per punto) e pagine per la tabella tornei.
Uscita: data/reports/storico_diretta/ (report.md, storico.json, raw/)."""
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

OUT = pathlib.Path("data/reports/storico_diretta")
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




# =====================================================================
# Profondita' dello storico diretta.it + pagine per la tabella tornei
# =====================================================================
CATS = ["atp-singolare", "wta-singolare", "challenger-uomini-singolare", "challenger-donne-singolare"]
TEST = [("atp-singolare", "roma"), ("atp-singolare", "us-open"), ("atp-singolare", "adelaide"),
        ("wta-singolare", "roma"), ("wta-singolare", "us-open"), ("wta-singolare", "adelaide")]
YEARS = [int(y) for y in (os.environ.get("ANNI") or "2022,2023,2024,2025").split(",")]
ITALIANI = ("bet365.it", "Sisal", "SNAI", "Eurobet.it", "GoldBet", "Lottomatica", "BetflagIT", "Planetwin365")
FEED_IDS = ("ZA", "ZB", "ZC", "ZE", "ZEE", "ZH", "ZHS", "ZL")


def page_info(html):
    """Id del torneo e della stagione presenti nella pagina."""
    info = {}
    for k in FEED_IDS:
        m = re.search(r"[~`]" + k + r"÷([^¬]*)", html or "") or re.search(r"\b" + k + r"÷([^¬]*)", html or "")
        if m:
            info[k] = m.group(1)[:80]
    for k in ("tournament_id", "country_id", "tournamentStageId", "season_id", "tournament_season"):
        m = re.search(k + r"\W{1,4}([A-Za-z0-9]+)", html or "")
        if m:
            info[k] = m.group(1)
    info["feed_iniziali"] = re.findall(r'cjs\.initialFeeds\["([^"]+)"\]', html or "")
    info["mostra_altri"] = "Mostra più incontri" in (html or "")
    return info


def finished(recs):
    out, seen = [], set()
    for r in recs:
        if r.get("AB") == "3" and r["AA"] not in seen:
            seen.add(r["AA"])
            out.append(r)
    return out


def try_more(cat, slug, info, n_page):
    """Prova i feed a pagine 'tr_' per avere tutte le partite (le pagine HTML ne mostrano una parte)."""
    tries = []
    tid, cid = info.get("tournament_id") or info.get("ZEE"), info.get("country_id") or info.get("ZHS")
    for sid_key in ("ZB", "ZC", "ZE", "tournamentStageId"):
        sid = info.get(sid_key)
        if not (tid and cid and sid):
            continue
        url = "%s/x/feed/tr_2_%s_%s_%s_1_1_it_1" % (DI, cid, tid, sid)
        st, txt = http_get(url, feed_headers())
        recs = parse_feed(txt) if st == 200 else []
        tries.append({"chiave": sid_key, "http": st, "partite": len(recs)})
        pause()
        if recs:
            allr, page = list(recs), 2
            while page < 15:
                st, txt = http_get(url.replace("_1_1_it_1", "_%d_1_it_1" % page), feed_headers())
                more = parse_feed(txt) if st == 200 else []
                pause()
                if not more:
                    break
                allr += more
                page += 1
            return tries, allr
    return tries, None


def check_match(r):
    eid = r["AA"]
    row = {"id": eid, "data": ts_of(r).date().isoformat() if ts_of(r) else None, "turno": r.get("ER"),
           "giocatori": "%s - %s" % (r.get("AE"), r.get("AF"))}
    st, obj, txt = di_odds(eid)
    a = di_analyse_odds(obj) if obj else None
    row["quote_http"] = st
    books = (a or {}).get("bookmaker", {})
    row["book_con_vincente"] = sorted(b for b, m in books.items() if "HOME_AWAY/FULL_TIME" in m)
    row["italiani"] = [b for b in ITALIANI if b in books]
    row["sisal_linee_totale"] = len(books.get("Sisal", {}).get("OVER_UNDER/FULL_TIME", {}).get("linee", []))
    row["quote_con_apertura"] = pct(a["con_apertura"], a["quote"]) if a else "-"
    pause()
    for name, feed in (("statistiche", "df_st_1_%s" % eid), ("punto_per_punto", "df_mh_1_%s" % eid)):
        st, txt = http_get("%s/x/feed/%s" % (DI, feed), feed_headers())
        row[name] = len(txt or "") if st == 200 else "HTTP %s" % st
        pause()
    return row


def edition_links(html, cat, slug):
    links = set(re.findall(r'href="(?:https://www\.diretta\.it)?(/tennis/%s/(%s-(\d{4}))/)"' % (cat, re.escape(slug)), html or ""))
    return {int(y): s for _, s, y in links}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    st, html = http_get(DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        SIGN["v"] = m.group(1)
    data = {"categorie": {}, "tornei": [], "errori": []}
    # 1) pagine di categoria (per la tabella tornei)
    for cat in CATS:
        st, html = http_get("%s/tennis/%s/" % (DI, cat))
        slugs = sorted(set(re.findall(r'href="/tennis/%s/([a-z0-9-]+)/"' % cat, html or "")))
        data["categorie"][cat] = {"http": st, "tornei_linkati": len(slugs), "esempi": slugs[:15],
                                  "info": page_info(html)}
        save_raw("categoria_%s.html" % cat, html, 400000)
        pause()
    # 2) profondita' dello storico
    saved_archive = False
    for cat, slug in TEST:
        ent = {"torneo": "%s/%s" % (cat, slug), "edizioni": {}}
        st, html = http_get("%s/tennis/%s/%s/archivio/" % (DI, cat, slug))
        ent["archivio_http"] = st
        if not saved_archive and st == 200:
            save_raw("archivio_%s_%s.html" % (cat, slug), html, 400000)
            saved_archive = True
        eds = edition_links(html, cat, slug)
        ent["anni_in_archivio"] = sorted(eds)
        if not eds:
            data["errori"].append("archivio %s/%s: nessuna edizione riconosciuta (vedi raw)" % (cat, slug))
            save_raw("archivio_%s_%s.html" % (cat, slug), html, 400000)
        pause()
        for year in YEARS:
            ed = eds.get(year, "%s-%d" % (slug, year))
            st, html = http_get("%s/tennis/%s/%s/risultati/" % (DI, cat, ed))
            pause()
            e = {"slug": ed, "http": st}
            if st != 200:
                ent["edizioni"][year] = e
                continue
            info = page_info(html)
            recs = finished(parse_feed(html))
            e.update({"partite_pagina": len(recs), "info": info})
            if info.get("mostra_altri") and year == YEARS[0]:
                tries, allr = try_more(cat, ed, info, 1)
                e["feed_pagine"] = tries
                if allr:
                    e["partite_feed"] = len(finished(allr))
            if year == YEARS[0] and slug == TEST[0][1]:
                save_raw("risultati_%s.html" % ed, html, 400000)
            picks = [recs[i] for i in sorted({0, len(recs) // 2, len(recs) - 1}) if recs]
            e["prove"] = []
            for r in picks:
                try:
                    e["prove"].append(check_match(r))
                except Exception as ex:
                    e["prove"].append({"errore": str(ex)})
            ent["edizioni"][year] = e
            log("%s %s: %s partite, prove %d" % (ent["torneo"], year, len(recs), len(e["prove"])))
        data["tornei"].append(ent)
        (OUT / "storico.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, default=list), encoding="utf-8")
    (OUT / "storico.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, default=list), encoding="utf-8")
    (OUT / "report.md").write_text(report(data), encoding="utf-8")


def report(d):
    L = ["# Storico diretta.it – profondità", "", "Eseguito: %s UTC" % datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"), "",
         "## Pagine di categoria", ""]
    for c, v in d["categorie"].items():
        L.append("- %s: HTTP %s, tornei linkati %s" % (c, v["http"], v["tornei_linkati"]))
    L += ["", "## Edizioni passate (3 partite di prova per edizione: prima, centrale, ultima)", "",
          "| Torneo | Anno | Partite | Vincente: book (prova) | Italiani | Linee totale Sisal | Statistiche | Punto per punto |",
          "|---|---|---|---|---|---|---|---|"]
    for t in d["tornei"]:
        for y, e in sorted(t["edizioni"].items()):
            pr = e.get("prove") or []
            L.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                t["torneo"], y, e.get("partite_feed") or e.get("partite_pagina", "HTTP %s" % e.get("http")),
                " / ".join(str(len(p.get("book_con_vincente", []))) for p in pr),
                " / ".join(str(len(p.get("italiani", []))) for p in pr),
                " / ".join(str(p.get("sisal_linee_totale", "-")) for p in pr),
                " / ".join(str(p.get("statistiche", "-")) for p in pr),
                " / ".join(str(p.get("punto_per_punto", "-")) for p in pr)))
    L += ["", "Anni in archivio: " + "; ".join("%s %s" % (t["torneo"], t.get("anni_in_archivio")) for t in d["tornei"])]
    if d["errori"]:
        L += ["", "## Errori", ""] + ["- " + e for e in d["errori"]]
    L += ["", "## Registro", "", "```"] + LOG[-80:] + ["```"]
    return "\n".join(L)


if __name__ == "__main__":
    main()
