#!/usr/bin/env python3
"""Profondita' dello storico diretta.it tennis (quote italiane, statistiche, punto per punto) e pagine per la tabella tornei.
Uscita: data/reports/tornei/ (report.md, storico.json, raw/)."""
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

OUT = pathlib.Path("data/reports/tornei")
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





import csv

TE = "https://www.tennisexplorer.com"
YEARS = [int(y) for y in (os.environ.get("ANNI") or "2022,2023,2024,2025,2026").split(",")]
TAG_RE = re.compile(r"<[^>]+>")
SLAMS = {"australian-open": "Slam", "french-open": "Slam", "roland-garros": "Slam", "wimbledon": "Slam", "us-open": "Slam"}
EXCL = ("itf", "utr", "exhibition", "showdown", "teamtennis", "davis", "billie", "united-cup", "hopman", "laver",
        "next-gen", "olympic", "championship", "invitational", "kooyong", "mubadala", "six-kings", "hurlingham",
        "battle", "tie-break", "fed-cup", "team", "world-tennis-league", "boodles", "giorgio", "atp-cup")
# traduzioni dei nomi di citta' usate da diretta.it
TRAD = {"rome": ["roma", "rome"], "munich": ["monaco"], "hamburg": ["amburgo"], "stuttgart": ["stoccarda"],
        "barcelona": ["barcellona"], "beijing": ["pechino"], "london": ["londra"], "marseille": ["marsiglia"],
        "st-petersburg": ["san-pietroburgo"], "moscow": ["mosca"], "stockholm": ["stoccolma"], "zagreb": ["zagabria"],
        "umag": ["umago"], "basel": ["basilea"], "belgrade": ["belgrado"], "paris": ["parigi"], "geneva": ["ginevra", "geneva"],
        "berlin": ["berlino"], "seoul": ["seul"], "warsaw": ["varsavia", "warsaw"], "prague": ["praga"],
        "athens": ["atene"], "brussels": ["bruxelles"], "lisbon": ["lisbona"], "vienna": ["vienna"], "dubai": ["dubai"],
        "cincinnati": ["cincinnati"], "montreal": ["montreal"], "toronto": ["toronto"], "monte-carlo": ["monte-carlo"],
        "s-hertogenbosch": ["s-hertogenbosch", "hertogenbosch"], "cluj-napoca": ["cluj-napoca"], "bad-homburg": ["bad-homburg"],
        "strasbourg": ["strasburgo"], "nottingham": ["nottingham"], "rabat": ["rabat"], "lyon": ["lione", "lyon"],
        "masters-cup-atp": ["finals-turin", "finals-torino", "finals-london"],
        "masters-cup-wta": ["finals-riyadh", "finals-cancun", "finals-guadalajara", "finals-fort-worth", "finals-indian-wells"],
        "french-open": ["french-open", "open-di-francia"], "queen-s-club": ["londra", "london", "queens-club"],
        "tokyo-japan-open": ["tokyo"], "bucharest": ["bucarest"], "portoroz-wta": ["portorose"], "portoroz": ["portorose"],
        "saint-petersburg": ["st-petersburg", "san-pietroburgo"], "wta-elite-trophy": ["zhuhai"], "hertogenbosch": ["s-hertogenbosch", "hertogenbosch"], "roland-garros": ["french-open", "open-di-francia"]}


def strip(x):
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", x or "").replace("&nbsp;", " ")).strip()


def top_level(html, tag):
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


def money(txt):
    m = re.search(r"([\d][\d,\. ]*)\s*(\$|€|£)", txt or "") or re.search(r"(\$|€|£)\s*([\d][\d,\. ]*)", txt or "")
    if not m:
        return None, None
    num, cur = (m.group(1), m.group(2)) if m.group(1)[0].isdigit() else (m.group(2), m.group(1))
    try:
        v = float(re.sub(r"[^\d]", "", num))
    except ValueError:
        return None, None
    return v, cur


def level(tour, slug, name, usd, draw):
    s = (slug or "").lower()
    if any(w in s for w in EXCL) or any(w in (name or "").lower() for w in ("exhibition", "itf", "utr")):
        return "escluso"
    base = re.sub(r"-(wta|atp)$", "", s)
    if base in SLAMS:
        return "Slam"
    if "masters-cup" in s or "finals" in s:
        return "Finals"
    if usd is None:
        return "?"
    if tour == "wta":
        return ("1000" if usd >= 2300000 else "500" if usd >= 700000 else "250" if usd >= 210000
                else "125" if usd >= 80000 else "ITF")
    return ("1000" if usd >= 4500000 else "500" if usd >= 1600000 else "250" if usd >= 420000
            else "Challenger" if usd >= 30000 else "ITF")


def te_calendar(tour, year):
    path = "atp-men" if tour == "atp" else "wta-women"
    st, html = http_get("%s/calendar/%s/%d/" % (TE, path, year))
    if st != 200:
        return st, []
    if year == YEARS[0] or "/%s/" % path not in html:
        save_raw("te_calendario_%s_%d.html" % (tour, year), html, 500000)
    rows = []
    for tr in top_level(html, "tr"):
        m = re.search(r'href="(?:https?://www\.tennisexplorer\.com)?/([a-z0-9-]+)/(\d{4})/%s/"' % path, tr)
        if not m:
            continue
        cells = [strip(c) for c in top_level(tr, "td")]
        d = re.search(r"(\d{2})\.(\d{2})\.\s*(\d{4})", " ".join(cells))
        usd, cur = None, None
        draw = None
        for i, c in enumerate(cells):
            v, cu = money(c)
            if v is not None and usd is None:
                usd, cur = v, cu
                for c2 in cells[i + 1:]:
                    if re.fullmatch(r"\d{1,3}", c2):
                        draw = int(c2)
                        break
        name_m = re.search(r'href="[^"]*/%s/%s/%s/"[^>]*>(.*?)</a>' % (re.escape(m.group(1)), m.group(2), path), tr, re.S)
        name = strip(name_m.group(1)) if name_m else m.group(1)
        sf = re.search(r'class="s-color"[^>]*>\s*<span title="([^"]+)"', tr)
        conv = usd * (1.1 if cur == "€" else 1.27 if cur == "£" else 1.0) if usd else None
        rows.append({"anno": year, "circuito": tour.upper(), "slug_te": m.group(1), "nome": name,
                     "inizio": "%s-%s-%s" % (d.group(3), d.group(2), d.group(1)) if d else "",
                     "montepremi": int(usd) if usd else "", "valuta": cur or "", "tabellone": draw or "", "superficie_te": sf.group(1) if sf else "",
                     "livello": level(tour, m.group(1), name, conv, draw)})
    if not rows:
        save_raw("te_calendario_%s_%d_vuoto.html" % (tour, year), html, 500000)
    return st, rows


MENU = {"ATP": [], "WTA": []}   # (nome, slug) dal menu di diretta.it


def norm(x):
    import unicodedata
    x = unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower()
    x = re.sub(r"\b(wta|atp|challenger)\b", " ", x)
    return re.sub(r"[^a-z0-9]+", "-", x).strip("-")


def candidates(te_slug, name, tour):
    base = re.sub(r"-(wta|atp)$", "", te_slug)
    base2 = re.sub(r"-\d+$", "", base)
    nm = norm(name)
    nm2 = re.sub(r"-\d+$", "", nm)
    out = []
    pool = TRAD.get(te_slug, []) + TRAD.get(base, []) + TRAD.get(base2, []) + [base, base2, nm]
    for mn, mu in MENU.get(tour, []):
        n = norm(mn)
        if n in (nm, nm2, base, base2) or mu in (base, base2) or n.startswith(nm2 + "-") or mu.startswith(base2 + "-"):
            pool.append(mu)
    for c in pool:
        if c and c not in out:
            out.append(c)
    return out[:10]


def diretta_archive(cat, slug):
    st, html = http_get("%s/tennis/%s/%s/archivio/" % (DI, cat, slug))
    if st != 200:
        return st, None
    eds = {}
    for name, url in re.findall(r'"name":"([^"]+)","url":"(\\/tennis\\/%s\\/[^"]+)"' % cat, html):
        url = url.replace("\\/", "/")
        y = re.search(r"(\d{4})(?:-\d{4})?$", name)
        if y:
            eds[int(y.group(1))] = url
    zl = re.search(r"ZL÷(/tennis/[^¬]+)", html)
    if zl and not zl.group(1).startswith("/tennis/%s/%s/" % (cat, slug)):
        return st, None   # rimandato a un altro torneo
    return st, eds


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rep = {"te": {}, "menu": {}, "errori": []}
    st, html = http_get(DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        SIGN["v"] = m.group(1)
    # elenchi tornei di diretta (prova degli indirizzi del menu, per il futuro)
    for cid in ("5724", "5725", "5729", "5730"):
        for u in ("/x/req/m_2_%s" % cid, "/x/feed/m_2_%s" % cid):
            st, txt = http_get(DI + u, feed_headers(), attempts=1)
            rep["menu"][u] = {"http": st, "lunghezza": len(txt or "")}
            if st == 200 and txt:
                save_raw("menu_%s.txt" % u.replace("/", "_"), txt, 200000)
                tour = {"5724": "ATP", "5725": "WTA"}.get(cid)
                if tour:
                    MENU[tour] = re.findall(r"MN÷([^¬]*)¬MU÷([^¬]*)", txt)
            pause()
    # 1) calendari TennisExplorer
    rows = []
    for year in YEARS:
        for tour in ("atp", "wta"):
            st, r = te_calendar(tour, year)
            rep["te"]["%s %d" % (tour, year)] = {"http": st, "tornei": len(r),
                                                 "livelli": dict(collections.Counter(x["livello"] for x in r))}
            rows += r
            log("TE calendario %s %d: %d tornei" % (tour, year, len(r)))
            pause()
    # 2) collegamento a diretta.it (solo ATP/WTA principali)
    main_lv = ("Slam", "1000", "500", "250", "Finals")
    arch = {}

    def get_arch(cat, c):
        if (cat, c) not in arch:
            st, eds = diretta_archive(cat, c)
            arch[(cat, c)] = eds or {}
            pause()
        return arch[(cat, c)]

    for r in rows:
        r.update({"categoria_diretta": "", "slug_diretta": "", "url_diretta": "", "collegamento": ""})
        if r["livello"] not in main_lv:
            continue
        cat = "atp-singolare" if r["circuito"] == "ATP" else "wta-singolare"
        any_found = None
        for c in candidates(r["slug_te"], r["nome"], r["circuito"]):
            eds = get_arch(cat, c)
            if not eds:
                continue
            any_found = any_found or c
            if r["anno"] in eds:
                r.update({"categoria_diretta": cat, "slug_diretta": c, "url_diretta": eds[r["anno"]], "collegamento": "ok"})
                break
        if not r["collegamento"]:
            r["collegamento"] = "torneo trovato (%s), anno assente" % any_found if any_found else "non trovato"
    # uscita
    ref = pathlib.Path("data/reference")
    ref.mkdir(parents=True, exist_ok=True)
    cols = ["anno", "circuito", "livello", "nome", "slug_te", "inizio", "montepremi", "valuta", "tabellone", "superficie_te",
            "categoria_diretta", "slug_diretta", "url_diretta", "collegamento"]
    rows.sort(key=lambda x: (x["anno"], x["circuito"], x["inizio"], x["slug_te"]))
    with open(ref / "tournaments.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    L = ["# Tabella tornei – report", "", "Eseguito: %s UTC" % datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"), "",
         "## Calendari TennisExplorer (tornei per livello)", ""]
    for k, v in rep["te"].items():
        L.append("- %s: HTTP %s, %d tornei, %s" % (k, v["http"], v["tornei"], v["livelli"]))
    L += ["", "## Collegamento a diretta.it (ATP/WTA principali)", ""]
    main_rows = [r for r in rows if r["livello"] in main_lv]
    for y in YEARS:
        for t in ("ATP", "WTA"):
            sub = [r for r in main_rows if r["anno"] == y and r["circuito"] == t]
            ok = sum(1 for r in sub if r["collegamento"].startswith("ok"))
            L.append("- %s %d: %d tornei, collegati %d" % (t, y, len(sub), ok))
    L += ["", "## Non collegati (da sistemare a mano)", ""]
    seen = set()
    for r in main_rows:
        if not r["collegamento"].startswith("ok") and (r["circuito"], r["slug_te"]) not in seen:
            seen.add((r["circuito"], r["slug_te"]))
            L.append("- %s %s %s (%s, %s): %s" % (r["circuito"], r["livello"], r["nome"], r["slug_te"], r["anno"], r["collegamento"]))
    L += ["", "## Livelli dubbi (montepremi mancante)", ""]
    L += ["- %s %s %s %s" % (r["anno"], r["circuito"], r["nome"], r["slug_te"]) for r in rows if r["livello"] == "?"][:60]
    L += ["", "## Indirizzi menu diretta.it", "", json.dumps(rep["menu"], ensure_ascii=False), "",
          "## Registro", "", "```"] + LOG[-40:] + ["```"]
    (OUT / "report.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()
