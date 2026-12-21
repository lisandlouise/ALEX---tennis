#!/usr/bin/env python3
"""Collector tennis per un mese: TennisExplorer + diretta.it sulle stesse partite, con collegamento.

Uso (GitHub Actions, workflow "Esegui script"): script = mese.py, opzioni = MESE=2026-11
Richiede data/reference/tournaments.csv (da tornei.py). Solo ATP e WTA principali (Slam, 1000, 500, 250, Finals).

Uscita:
  data/te/YYYY-MM/matches.csv.gz, odds_summary.csv.gz
  data/diretta/YYYY-MM/matches.csv.gz, odds_summary.csv.gz, stats.csv.gz, pbp.csv.gz
  data/links/YYYY-MM.csv                     collegamento TE <-> diretta
  data/players/players.csv                   identificativo unico giocatori
  data/reports/mese/YYYY-MM.md               report di qualita'
  data/work/YYYY-MM/*.jsonl                  avanzamento (permette di riprendere)

Solo libreria standard. Pausa fra le richieste, salvataggio progressivo, ripresa da dove si era fermato.
"""
import collections
import csv
import datetime
import gzip
import io
import json
import os
import pathlib
import random
import re
import statistics
import sys
import time
import unicodedata
import urllib.error
import urllib.request

MESE = YEAR = MONTH = None
MAX_MIN = float(os.environ.get("MAX_MINUTI", "320"))
PAUSE = float(os.environ.get("PAUSA", "1.0"))
TE_PAUSE = float(os.environ.get("TE_PAUSA", "2.5"))    # TennisExplorer: piu' lento, per non farsi bloccare
TE_PAUSE_VAR = float(os.environ.get("TE_PAUSA_VAR", "1.5"))
BLOCCO_ORE = float(os.environ.get("BLOCCO_ORE", "0"))   # >0: se TE blocca, ci si ferma per queste ore
MAX_MESI = int(os.environ.get("MAX_MESI", "0"))         # >0: al massimo questi mesi da lavorare per esecuzione
PAUSA_FILE = pathlib.Path("data/done/_te_pausa.txt")
BLOCKED = []
TE_MIN_QUOTA = 0.5        # TE deve avere almeno meta' delle partite diretta (se diretta > 50)
TE_TENTATIVI = int(os.environ.get("TE_TENTATIVI", "3"))
TE_TZ = int(os.environ.get("TE_FUSO", "1"))   # usato solo per "today/tomorrow"
from zoneinfo import ZoneInfo
TE_ZONE = ZoneInfo(os.environ.get("TE_ZONA", "Europe/Prague"))   # TennisExplorer: ora dell'Europa centrale, con ora legale


def te_local_to_utc(y, mo, d, hh, mi):
    return datetime.datetime(y, mo, d, hh, mi, tzinfo=TE_ZONE).astimezone(UTC)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
TE = "https://www.tennisexplorer.com"
DI = "https://www.diretta.it"
ODDS_URL = "https://global.ds.lsapp.eu/odds/pq_graphql"
MAIN_LV = ("Slam", "1000", "500", "250", "Finals")
WORK = None
T0 = time.time()
LOG = []
SIGN = {"v": "SW9D1eZo"}
UTC = datetime.timezone.utc
MONTH_START = MONTH_END = None


def set_month(m):
    global MESE, YEAR, MONTH, WORK, MONTH_START, MONTH_END
    MESE = m
    YEAR, MONTH = int(m[:4]), int(m[5:7])
    WORK = pathlib.Path("data/work") / m
    MONTH_START = datetime.datetime(YEAR, MONTH, 1, tzinfo=UTC)
    MONTH_END = datetime.datetime(YEAR + (MONTH == 12), MONTH % 12 + 1, 1, tzinfo=UTC)


def done_path():
    return pathlib.Path("data/done") / ("%s.txt" % MESE)


def month_list():
    """MESI='2026-11:2022-01' (dal piu' recente) oppure '2026-11,2026-10' oppure MESE='2026-11'."""
    spec = os.environ.get("MESI") or os.environ.get("MESE") or "2026-11"
    out = []
    for part in spec.split(","):
        part = part.strip()
        if ":" in part:
            a, b = part.split(":")
            y, mo = int(a[:4]), int(a[5:7])
            y2, mo2 = int(b[:4]), int(b[5:7])
            step = -1 if (y, mo) > (y2, mo2) else 1
            while True:
                out.append("%04d-%02d" % (y, mo))
                if (y, mo) == (y2, mo2):
                    break
                mo += step
                if mo == 0:
                    y, mo = y - 1, 12
                elif mo == 13:
                    y, mo = y + 1, 1
        elif part:
            out.append(part)
    return out


def log(m):
    print(m, flush=True)
    LOG.append(str(m))


def time_left(minutes=0):
    return time.time() - T0 < (MAX_MIN - minutes) * 60


def http_get(url, headers=None, timeout=60, attempts=3):
    h = {"User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9,en;q=0.8", "Accept": "*/*"}
    if headers:
        h.update(headers)
    last = (None, "")
    for i in range(attempts):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return r.status, data.decode(r.headers.get_content_charset() or "utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = (e.code, "")
            if e.code in (429, 500, 502, 503, 504) and i < attempts - 1:
                time.sleep(4 * (i + 1) ** 2)
                continue
            break
        except Exception as e:
            last = (None, "%s: %s" % (type(e).__name__, e))
            if i < attempts - 1:
                time.sleep(3 * (i + 1))
    return last


def pause():
    time.sleep(PAUSE + random.random() * 0.8)


def te_pause():
    time.sleep(TE_PAUSE + random.random() * TE_PAUSE_VAR)


def te_blocked(why):
    """TennisExplorer sembra bloccarci: si registra e (in modalita' lenta) ci si ferma per BLOCCO_ORE."""
    if not BLOCKED:
        log("BLOCCO TennisExplorer: %s" % why)
        BLOCKED.append(why)
        if BLOCCO_ORE > 0:
            until = datetime.datetime.now(UTC) + datetime.timedelta(hours=BLOCCO_ORE)
            PAUSA_FILE.parent.mkdir(parents=True, exist_ok=True)
            PAUSA_FILE.write_text("%s %s\n" % (until.isoformat()[:16], why[:200]), encoding="utf-8")


def fnum(x):
    try:
        v = float(str(x).replace(",", "."))
        return v if v == v else None
    except (TypeError, ValueError):
        return None


TAG_RE = re.compile(r"<[^>]+>")


def strip(x):
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", (x or "").replace("&nbsp;", " ").replace("&nbsp", " "))).strip()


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


def top_level_attrs(html, tag):
    """Come top_level, ma restituisce (attributi del tag, contenuto)."""
    out, depth, start, attrs = [], 0, None, ""
    for m in re.finditer(r"<(/?)%s(?=[\s>])([^>]*)>" % tag, html or "", re.I):
        if not m.group(1):
            if depth == 0:
                start, attrs = m.end(), m.group(2)
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                out.append((attrs, html[start:m.start()]))
    return out


TE_VERSION = 3   # 3 = orari TE con ora legale; 2 = colonne k1/k2 lette per classe (la v1 scambiava la colonna della linea per la quota over)


def load_jsonl(p):
    out = {}
    lines = []
    if p.exists():
        lines += p.read_text(encoding="utf-8").splitlines()
    pz = p.with_name(p.name + ".gz")
    if pz.exists():
        try:
            with gzip.open(pz, "rt", encoding="utf-8") as f:
                lines += f.read().splitlines()
        except (EOFError, OSError):
            pass
    if lines:
        for line in lines:
            try:
                o = json.loads(line)
                out[o["id"]] = o
            except Exception:
                pass
    return out


def append_jsonl(p, obj):
    """Accoda in un file .gz (piu' blocchi gzip uno dopo l'altro: si legge come un file unico)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p.with_name(p.name + ".gz"), "at", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def write_csv_gz(path, cols, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        f.write(buf.getvalue())


def norm_tokens(name):
    x = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return [t for t in re.split(r"[^a-z]+", x) if t]


def surname_tokens(name):
    """'Auger-Aliassime F.' -> ['auger','aliassime']; 'Ruud Casper' -> ['ruud','casper']."""
    toks = norm_tokens(name)
    if len(toks) > 1 and len(toks[-1]) == 1:
        toks = toks[:-1]
    return toks


# =====================================================================
# Tornei
# =====================================================================
def load_tournaments():
    p = pathlib.Path("data/reference/tournaments.csv")
    if not p.exists():
        raise SystemExit("ERRORE: manca data/reference/tournaments.csv (lanciare prima tornei.py)")
    rows = list(csv.DictReader(open(p, encoding="utf-8")))
    te = {}
    di = []
    for r in rows:
        if r["livello"] not in MAIN_LV:
            continue
        te[(r["slug_te"], int(r["anno"]), r["circuito"])] = r
        if r.get("url_diretta"):
            di.append(r)
    return te, di


# =====================================================================
# TennisExplorer
# =====================================================================
TS_RE = re.compile(r"(\d{2})\.(\d{2})\.\s*(\d{2}):(\d{2})")


def te_ts(txt, match_dt):
    """'03.11. 19:28' (fuso della pagina) -> datetime UTC; anno ricavato dalla data della partita."""
    m = TS_RE.search(txt or "")
    if not m or not match_dt:
        return None
    d, mo, hh, mi = map(int, m.groups())
    y = match_dt.year
    if mo > match_dt.month + 6:
        y -= 1
    elif mo + 6 < match_dt.month:
        y += 1
    try:
        return te_local_to_utc(y, mo, d, hh, mi)
    except ValueError:
        return None


def te_day(tour, day):
    url = "%s/results/?type=%s-single&year=%d&month=%d&day=%d" % (TE, tour, day.year, day.month, day.day)
    st, html = http_get(url)
    if st in (403, 429, 503):
        te_blocked("pagina giorno %s %s: HTTP %s" % (tour, day, st))
    if st != 200:
        return st, []
    if "match-detail" not in html and ("result" not in html or len(html) < 20000):
        # pagina senza tabella risultati: possibile blocco (captcha o pagina vuota)
        log("TE %s %s: pagina senza risultati (%d caratteri)" % (tour, day, len(html)))
        te_blocked("pagina giorno %s %s senza risultati (%d caratteri): %s" % (tour, day, len(html), strip(html)[:150]))
        return "vuota", []
    out, cur, seen = [], None, set()
    for m in re.finditer(r'href="(/([a-z0-9-]+)/(\d{4})/(?:atp|wta)-(?:men|women)/)"|href="/match-detail/\?id=(\d+)"', html):
        if m.group(1):
            cur = (m.group(2), int(m.group(3)))
        elif m.group(4) and m.group(4) not in seen and cur:
            seen.add(m.group(4))
            out.append({"id": m.group(4), "slug_te": cur[0], "anno": cur[1], "circuito": tour.upper()})
    return st, out


def te_cell(c, match_dt):
    """Una cella di quota: ultima quota + orario, apertura + orario."""
    inner = re.search(r'class="odds-in[^"]*">\s*([\d.]+)', c)
    cur = fnum(inner.group(1)) if inner else fnum(strip(c).split(" ")[0] if strip(c) else None)
    if cur is None:
        return None
    rows = top_level(c.split("odds-change-div", 1)[1], "tr") if "odds-change-div" in c else []
    last_t, open_v, open_t, raw_last, raw_open = None, None, None, "", ""
    seen_open = False
    for tr in rows:
        txt = strip(tr)
        if "Opening" in txt:
            seen_open = True
            continue
        tds = [strip(x) for x in top_level(tr, "td")]
        if len(tds) >= 2 and TS_RE.search(tds[0]):
            if not seen_open and last_t is None:
                last_t, raw_last = te_ts(tds[0], match_dt), tds[0]
            elif seen_open:
                open_t, open_v, raw_open = te_ts(tds[0], match_dt), fnum(tds[1]), tds[0]
    return {"ultima": cur, "ultima_t": last_t, "apertura": open_v if open_v is not None else cur,
            "apertura_t": open_t, "testo_ultima": raw_last, "testo_apertura": raw_open, "mosso": bool(rows)}


def te_market_name(menu, head):
    h = head.lower()
    if menu == "Home/Away":
        return "vincente", "match", None
    if menu == "Over/Under":
        m = re.search(r"([\d.]+)\s*(sets?|games?)", h)
        if m:
            return ("totale_set" if m.group(2).startswith("set") else "totale_game"), "match", fnum(m.group(1))
    if menu == "Asian Handicap":
        m = re.search(r"([+-]?[\d.]+)\s*(sets?|games?)", h)
        if m:
            return ("handicap_set" if m.group(2).startswith("set") else "handicap_game"), "match", fnum(m.group(1))
    return None, None, None


def te_match(mid, meta):
    st, html = http_get("%s/match-detail/?id=%s" % (TE, mid))
    if st in (403, 429, 503):
        te_blocked("pagina partita %s: HTTP %s" % (mid, st))
    if st != 200:
        return {"id": mid, "errore": "HTTP %s" % st}
    if 'class="plName"' not in html:
        te_blocked("pagina partita %s senza giocatori (%d caratteri): %s" % (mid, len(html), strip(html)[:150]))
        return {"id": mid, "errore": "pagina partita vuota (blocco?)"}
    head = re.search(r'<div class="box boxBasic lGray"><span class="upper">([^<]+)</span>,\s*(\d{2}):(\d{2})?(.*?)</div>', html, re.S)
    match_dt, rnd, surf = None, "", ""
    dm = None
    if head:
        dm = re.match(r"\s*(\d{2})\.(\d{2})\.(\d{4})", head.group(1))
        if not dm:
            rel = {"today": 0, "tomorrow": 1, "yesterday": -1}.get(head.group(1).strip().lower())
            if rel is not None:
                loc = (datetime.datetime.now(TE_ZONE) + datetime.timedelta(days=rel)).date()
                dm = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", loc.strftime("%d.%m.%Y"))
    if head and dm:
        d, mo, y = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        hh = int(head.group(2) or 0)
        mi = int(head.group(3) or 0)
        match_dt = te_local_to_utc(y, mo, d, hh, mi)
        rest = [strip(x) for x in strip(head.group(4)).split(",")]
        rest = [x for x in rest if x]
        rnd = rest[1] if len(rest) > 1 else ""
        surf = rest[2] if len(rest) > 2 else ""
    players = re.findall(r'<th class="plName"[^>]*><a href="/player/([^"/]+)/?">([^<]+)</a>', html)
    score = re.search(r'<td class="gScore">(.*?)</td>', html, re.S)
    score_txt = strip(score.group(1)) if score else ""
    sets = re.findall(r"(\d+)-(\d+)(?:\((\d+)\))?", score_txt.split("(", 1)[1] if "(" in score_txt else "")
    sw = re.match(r"\s*(\d)\s*:\s*(\d)", score_txt)
    flag = re.search(r"ret|w/o|walk|scr|def", html[html.find('class="gScore"'):html.find('class="gScore"') + 400] if score else "", re.I)
    m = {"id": mid, "slug_te": meta["slug_te"], "anno": meta["anno"], "circuito": meta["circuito"],
         "inizio_utc": match_dt.isoformat() if match_dt else "", "turno": rnd, "superficie_te": surf,
         "g1": players[0][1].strip() if players else "", "g1_te": players[0][0] if players else "",
         "g2": players[1][1].strip() if len(players) > 1 else "", "g2_te": players[1][0] if len(players) > 1 else "",
         "set_g1": int(sw.group(1)) if sw else "", "set_g2": int(sw.group(2)) if sw else "",
         "punteggio": score_txt, "ritiro_wo": flag.group(0) if flag else "",
         "n_set": len(sets), "qualificazione": int("qualif" in rnd.lower())}
    # quote
    menus = {k: strip(re.sub(r"\(\d+\)", "", v)) for k, v in re.findall(r'id="oddsMenu-(\d+)"[^>]*>(.*?)</li>', html, re.S)}
    odds = []
    for sec in re.split(r'(?=<div[^>]+id="oddsMenu-\d+-data")', html)[1:]:
        mm = re.match(r'<div[^>]+id="oddsMenu-(\d+)-data"', sec)
        menu = menus.get(mm.group(1), "")
        if menu not in ("Home/Away", "Over/Under", "Asian Handicap"):
            continue
        table = top_level(sec, "table")
        if not table:
            continue
        mk, scope, line = (te_market_name(menu, "") if menu == "Home/Away" else (None, None, None))
        for tr_attrs, tr in top_level_attrs(table[0], "tr"):
            cells = top_level_attrs(tr, "td")
            if not cells:
                continue
            first = strip(cells[0][1])
            if "odds-type" in tr_attrs or (len(cells) == 1 and menu != "Home/Away"):
                mk, scope, line = te_market_name(menu, first)
                continue
            if "odds-head" in tr_attrs or "average" in tr_attrs:
                continue
            if mk is None or len(cells) < 3 or not first or first.lower().startswith("average"):
                continue
            book = first
            k1 = [c for a, c in cells if re.search(r'class="[^"]*\bk1\b', a)]
            k2 = [c for a, c in cells if re.search(r'class="[^"]*\bk2\b', a)]
            if not (k1 and k2):
                continue
            val = [strip(c) for a, c in cells if 'class="value' in a]
            if val and fnum(val[0]) is not None and line is not None and abs(fnum(val[0]) - abs(line)) > 0.01 \
                    and abs(fnum(val[0]) - line) > 0.01:
                line = fnum(val[0])
            for side, c in (("1", k1[0]), ("2", k2[0])):
                cell = te_cell(c, match_dt)
                if not cell:
                    continue
                after = bool(match_dt and cell["ultima_t"] and cell["ultima_t"] > match_dt)
                odds.append({"match_id": mid, "bookmaker": book, "mercato": mk, "periodo": scope,
                             "linea": "" if line is None else line, "lato": side,
                             "apertura": cell["apertura"], "apertura_utc": cell["apertura_t"].isoformat() if cell["apertura_t"] else "",
                             "chiusura": cell["ultima"], "chiusura_utc": cell["ultima_t"].isoformat() if cell["ultima_t"] else "",
                             "testo_apertura": cell["testo_apertura"], "testo_chiusura": cell["testo_ultima"],
                             "dopo_inizio": int(after), "mosso": int(cell["mosso"])})
    m["odds"] = odds
    m["v"] = TE_VERSION
    return m


# =====================================================================
# diretta.it
# =====================================================================
def feed_headers():
    return {"x-fsign": SIGN["v"], "Referer": DI + "/", "Origin": DI}


ZL = {}


def parse_feed(text):
    recs, stage = [], None
    for chunk in re.split(r"\\?~", text or ""):
        if chunk.startswith("ZA÷"):
            stage = chunk[3:].split("¬", 1)[0]
            zl = re.search(r"ZL÷([^¬]*)", chunk)
            ZL["v"] = zl.group(1) if zl else ""
        elif chunk.startswith("AA÷"):
            parts = chunk.split("¬")
            f = {"AA": parts[0][3:]}
            for p in parts[1:]:
                if "÷" in p:
                    k, v = p.split("÷", 1)
                    f.setdefault(k, v)
            f["_stage"] = stage
            f["_zl"] = ZL.get("v", "")
            recs.append(f)
    return recs


def di_list(trow):
    url = DI + trow["url_diretta"].rstrip("/") + "/risultati/"
    st, html = http_get(url)
    if st != 200:
        return st, []
    out = []
    for r in parse_feed(html):
        try:
            t = datetime.datetime.fromtimestamp(int(r.get("AD")), UTC)
        except Exception:
            continue
        if MONTH_START <= t < MONTH_END and r.get("AB") == "3":
            r["_t"] = t
            out.append(r)
    return st, out


def di_sets(r):
    sets = []
    for hk, ak, th, ta in (("BA", "BB", "DA", "DB"), ("BC", "BD", "DC", "DD"), ("BE", "BF", "DE", "DF"),
                           ("BG", "BH", "DG", "DH"), ("BI", "BJ", "DI", "DJ")):
        if r.get(hk) not in (None, "") and r.get(ak) not in (None, ""):
            s = "%s-%s" % (r[hk], r[ak])
            if r.get(th) or r.get(ta):
                s += "(%s-%s)" % (r.get(th, ""), r.get(ta, ""))
            sets.append(s)
    return " ".join(sets)


MK_DI = {"HOME_AWAY": "vincente", "OVER_UNDER": "totale", "ASIAN_HANDICAP": "handicap"}
SCOPE_DI = {"FULL_TIME": "match", "FIRST_SET": "set1", "SECOND_SET": "set2"}


def di_odds(eid, hp, ap):
    q = "?_hash=oce&eventId=%s&projectId=400&geoIpCode=IT&geoIpSubdivisionCode=" % eid
    st, txt = http_get(ODDS_URL + q, {"Origin": DI, "Referer": DI + "/", "Accept": "application/json"})
    if st != 200:
        return "HTTP %s" % st, []
    try:
        fo = json.loads(txt)["data"]["findOddsByEventId"]
    except Exception:
        return "formato", []
    if not isinstance(fo, dict):
        return "nessuna", []
    names = {}
    for b in ((fo.get("settings") or {}).get("bookmakers") or []):
        bm = b.get("bookmaker") or {}
        if bm.get("id") is not None:
            names[str(bm["id"])] = str(bm.get("name") or "")
    rows = []
    for o in fo.get("odds") or []:
        bt, sc = o.get("bettingType"), o.get("bettingScope")
        if bt not in MK_DI or sc not in SCOPE_DI:
            continue
        book = names.get(str(o.get("bookmakerId")), str(o.get("bookmakerId")))
        for it in o.get("odds") or []:
            h = it.get("handicap")
            hv = fnum(h.get("value")) if isinstance(h, dict) else fnum(h)
            htype = (h.get("type") if isinstance(h, dict) else "") or ""
            mk = MK_DI[bt]
            if mk != "vincente":
                mk += "_set" if htype.upper() == "SETS" else "_game"
            pid = it.get("eventParticipantId")
            sel = str(it.get("selection") or "").upper()
            if mk.startswith("totale"):
                side = "1" if sel == "OVER" else "2" if sel == "UNDER" else ""
            else:
                side = "1" if pid and pid == hp else "2" if pid and pid == ap else ""
            if not side:
                continue
            line = hv
            if mk.startswith("handicap") and side == "2" and hv is not None:
                line = -hv   # linea sempre dal punto di vista del giocatore 1
            rows.append({"match_id": eid, "bookmaker": book, "mercato": mk, "periodo": SCOPE_DI[sc],
                         "linea": "" if line is None else line, "lato": side,
                         "apertura": fnum(it.get("opening")), "chiusura": fnum(it.get("value")),
                         "attiva": int(it.get("active") is not False), "esito": (it.get("result") or "")[:1]})
    return "ok" if rows else "nessuna", rows


def feed_pairs_chunks(text):
    for chunk in re.split(r"\\?~", text or ""):
        d = {}
        for p in chunk.split("¬"):
            if "÷" in p:
                k, v = p.split("÷", 1)
                d.setdefault(k, v)
        if d:
            yield d


def di_stats(eid):
    st, txt = http_get("%s/x/feed/df_st_1_%s" % (DI, eid), feed_headers())
    if st != 200:
        return []
    rows, period, section = [], "", ""
    for d in feed_pairs_chunks(txt):
        if "SE" in d:
            period = d["SE"]
        if "SF" in d:
            section = d["SF"]
        if "SG" in d:
            rows.append({"match_id": eid, "periodo": period, "sezione": section, "voce": d["SG"],
                         "g1": d.get("SH", ""), "g2": d.get("SI", "")})
    return rows


def di_pbp(eid):
    st, txt = http_get("%s/x/feed/df_mh_1_%s" % (DI, eid), feed_headers())
    if st != 200:
        return []
    rows, cur_set, n = [], "", 0
    for d in feed_pairs_chunks(txt):
        if "HA" in d:
            cur_set, n = d["HA"], 0
        if "HL" in d or "HK" in d:
            n += 1
            rows.append({"match_id": eid, "set": cur_set, "game": n, "game_g1": d.get("HC", ""), "game_g2": d.get("HE", ""),
                         "serve": d.get("HG", ""), "vince": d.get("HK", ""), "break_subito": d.get("HH", ""),
                         "punti": d.get("HL", "")})
    return rows


def split_pbp(rows):
    """Separa i punti del tie-break (che diretta.it mette come righe 'game') dai game veri.
    Riga del game di tie-break: senza chi serve e senza punti (es. 6-7). Punti del tie-break: con chi serve, senza punti."""
    games, tb = [], []
    by_set = collections.OrderedDict()
    for r in rows:
        by_set.setdefault(r["set"], []).append(r)
    for st, rs in by_set.items():
        has_tb = any(not r.get("serve") and not r.get("punti") for r in rs)
        n_g = n_p = 0
        for r in rs:
            if has_tb and r.get("serve") and not r.get("punti"):
                n_p += 1
                tb.append({"match_id": r["match_id"], "set": st, "punto": n_p, "punti_g1": r["game_g1"], "punti_g2": r["game_g2"],
                           "serve": r["serve"], "vince": r["vince"], "perso_al_servizio": r.get("break_subito", "")})
            else:
                n_g += 1
                g = dict(r)
                g["game"] = n_g
                g["tiebreak"] = int(not r.get("serve") and not r.get("punti"))
                games.append(g)
    return games, tb


def pbp_check(m):
    """True se il numero di game del punto per punto coincide con il punteggio."""
    games, _ = split_pbp(m.get("pbp") or [])
    if not games:
        return None
    sets = re.findall(r"(\d+)-(\d+)", re.sub(r"\(\d+-\d+\)", "", m.get("punteggio", "")))
    exp = sum(int(a) + int(b) for a, b in sets)
    return len(games) == exp


def di_match(r, trow):
    eid = r["AA"]
    m = {"id": eid, "torneo": r.get("_stage", ""), "anno": trow["anno"], "circuito": trow["circuito"],
         "livello": trow["livello"], "slug_te": trow["slug_te"], "inizio_utc": r["_t"].isoformat(),
         "turno": r.get("ER", ""), "g1": r.get("AE", ""), "g2": r.get("AF", ""),
         "g1_id": r.get("PX", ""), "g2_id": r.get("PY", ""), "g1_slug": r.get("WU", ""), "g2_slug": r.get("WV", ""),
         "set_g1": r.get("AG", ""), "set_g2": r.get("AH", ""), "punteggio": di_sets(r),
         "stato": r.get("AB", ""), "stato_dettaglio": r.get("AC", ""), "vincitore": r.get("AS", ""),
         "superficie": (r.get("_stage", "").rsplit(",", 1)[-1].strip() if "," in r.get("_stage", "") else ""),
         "qualificazione": int("qualific" in r.get("_stage", "").lower()),
         "ritiro_wo": {"8": "ritiro", "9": "walkover"}.get(r.get("AC", ""), "")}
    kind, odds = di_odds(eid, r.get("JA"), r.get("JB"))
    m["quote_esito"] = kind
    pause()
    m["odds"] = odds
    m["stats"] = di_stats(eid)
    pause()
    m["pbp"] = di_pbp(eid)
    pause()
    return m


# =====================================================================
# Collegamento
# =====================================================================
def split_di(name):
    """diretta 'Tirante T. A.' / 'Struff J-L.' / 'Wang Xin.' -> (cognome, iniziali)."""
    parts = (name or "").split()
    sur, ini = [], []
    for p in parts:
        (ini if ini or p.endswith(".") else sur).append(p)
    return norm_tokens(" ".join(sur)), norm_tokens(" ".join(ini))


def same_player(di_name, te_name):
    """di_name stile diretta ('Cerundolo J. M.'), te_name stile TE ('Cerundolo Juan Manuel')."""
    sur, ini = split_di(di_name)
    tt = norm_tokens(te_name)
    if not sur or not tt:
        return False
    if not set(sur) <= set(tt):
        return False
    rest = [t for t in tt if t not in sur]
    if ini and rest:
        return any(r.startswith(ini[0]) for r in rest)
    return True


def link(te_ms, di_ms):
    by_day = collections.defaultdict(list)
    for d in di_ms:
        by_day[d["inizio_utc"][:10]].append(d)
    links, used = [], set()
    for t in te_ms:
        if not t.get("inizio_utc"):
            continue
        dt = datetime.datetime.fromisoformat(t["inizio_utc"])
        cands = []
        for off in (0, -1, 1):
            cands += by_day[(dt + datetime.timedelta(days=off)).date().isoformat()]
        best = None
        for d in cands:
            if d["id"] in used:
                continue
            if same_player(d["g1"], t["g1"]) and same_player(d["g2"], t["g2"]):
                best, inv = d, 0
            elif same_player(d["g1"], t["g2"]) and same_player(d["g2"], t["g1"]):
                best, inv = d, 1
            if best:
                break
        if best:
            used.add(best["id"])
            gap = abs((datetime.datetime.fromisoformat(best["inizio_utc"]) - dt).total_seconds()) / 60
            links.append({"te_id": t["id"], "diretta_id": best["id"], "invertiti": inv,
                          "diff_inizio_min": round(gap), "te_g1": t["g1"], "te_g2": t["g2"],
                          "di_g1": best["g1"], "di_g2": best["g2"]})
    return links


def build_players(te_ms, di_ms, links):
    p = pathlib.Path("data/players/players.csv")
    old = list(csv.DictReader(open(p, encoding="utf-8"))) if p.exists() else []
    by_di = {r["id_diretta"]: r for r in old if r.get("id_diretta")}
    by_te = {r["id_te"]: r for r in old if r.get("id_te")}
    nxt = max([int(r["id"][1:]) for r in old if r["id"][1:].isdigit()] + [0]) + 1
    tm = {t["id"]: t for t in te_ms}
    dm = {d["id"]: d for d in di_ms}
    dubbi = []

    def upsert(di_id, di_name, te_id, te_name):
        nonlocal nxt
        r = by_di.get(di_id) if di_id else None
        r2 = by_te.get(te_id) if te_id else None
        if r and r2 and r is not r2:
            # due righe per lo stesso giocatore (una solo diretta, una solo TE): si uniscono
            if (r["id_te"] and r["id_te"] != te_id) or (r2["id_diretta"] and r2["id_diretta"] != di_id):
                dubbi.append("%s (%s) / %s (%s)" % (di_name, di_id, te_name, te_id))
                return
            keep, drop = (r, r2) if r["id"] < r2["id"] else (r2, r)
            keep["id_te"], keep["id_diretta"] = te_id, di_id
            keep["varianti"] = "|".join(sorted(set(filter(None, (keep["varianti"] + "|" + drop["varianti"]).split("|")))))
            old.remove(drop)
            by_di[di_id] = by_te[te_id] = keep
            r = keep
        r = r or r2
        if not r:
            r = {"id": "P%05d" % nxt, "nome": "", "id_te": "", "id_diretta": "", "varianti": ""}
            nxt += 1
            old.append(r)
        if di_id:
            r["id_diretta"] = di_id
            by_di[di_id] = r
        if te_id:
            r["id_te"] = te_id
            by_te[te_id] = r
        r["nome"] = r["nome"] or te_name or di_name
        var = set(filter(None, r["varianti"].split("|"))) | {x for x in (di_name, te_name) if x}
        r["varianti"] = "|".join(sorted(var))

    for l in links:
        t, d = tm[l["te_id"]], dm[l["diretta_id"]]
        pairs = [(1, 1), (2, 2)] if not l["invertiti"] else [(1, 2), (2, 1)]
        for a, b in pairs:
            upsert(d["g%d_id" % b], d["g%d" % b], t["g%d_te" % a], t["g%d" % a])
    linked_te = {l["te_id"] for l in links}
    linked_di = {l["diretta_id"] for l in links}
    for t in te_ms:
        if t["id"] not in linked_te:
            for a in (1, 2):
                upsert("", "", t.get("g%d_te" % a), t.get("g%d" % a))
    for d in di_ms:
        if d["id"] not in linked_di:
            for b in (1, 2):
                upsert(d.get("g%d_id" % b), d.get("g%d" % b), "", "")
    # doppioni: un giocatore solo TE e uno solo diretta con lo stesso cognome e iniziale
    only_te = [r for r in old if r["id_te"] and not r["id_diretta"]]
    only_di = [r for r in old if r["id_diretta"] and not r["id_te"]]
    DOPPIONI[0] = sum(1 for a in only_te for b in only_di
                      if any(same_player(v, a["nome"]) for v in b["varianti"].split("|") if v))
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", "nome", "id_te", "id_diretta", "varianti"])
        w.writeheader()
        w.writerows(sorted(old, key=lambda r: r["id"]))
    return len(old), dubbi


# =====================================================================
# Report
# =====================================================================
DOPPIONI = [0]
RETRY = []
TE_DI_BOOK = {"bet365": "bet365.it", "bwin": "bwin.it", "William Hill": "WilliamHill.it", "Betsson": "BetssonIT"}
CLONI = ("GoldBet", "Lottomatica", "BetflagIT", "Planetwin365")


def pct(a, b):
    return "%d%%" % round(100.0 * a / b) if b else "-"


def report(te_ms, di_ms, links, te_err, di_err, n_players, dubbi, te_days):
    L = ["# Mese di prova %s – report" % MESE, "",
         "Eseguito: %s UTC" % datetime.datetime.now(UTC).strftime("%Y-%m-%d %H:%M"), "",
         "## Partite", "",
         "- TennisExplorer: %d partite ATP/WTA principali scaricate (%d errori)" % (len(te_ms), len(te_err)),
         "- diretta.it: %d partite scaricate (%d errori)" % (len(di_ms), len(di_err)),
         "- Collegate: %d (%s delle TE, %s delle diretta)" % (len(links), pct(len(links), len(te_ms)), pct(len(links), len(di_ms))),
         "- Differenza orario di inizio tra le fonti (minuti, mediana): %s" % (statistics.median([l["diff_inizio_min"] for l in links]) if links else "-"),
         "- Giocatori in players.csv: %d; casi dubbi: %d; doppioni (stesso nome, senza uno dei due id): %d" % (n_players, len(dubbi), DOPPIONI[0]),
         "- Partite con game del punto per punto = game del punteggio: %d su %d con punto per punto (tie-break separati in pbp_tiebreak)" % (
             sum(1 for d in di_ms if pbp_check(d)), sum(1 for d in di_ms if pbp_check(d) is not None)), ""]
    per = collections.Counter((m["circuito"], m.get("livello") or "", "qualif." if m.get("qualificazione") else "tabellone") for m in di_ms)
    L += ["Partite diretta per circuito e livello: " + ", ".join("%s %s %s: %d" % (a, b, q, c) for (a, b, q), c in sorted(per.items())), ""]
    # non collegate
    lt = {l["te_id"] for l in links}
    ld = {l["diretta_id"] for l in links}
    nt = [t for t in te_ms if t["id"] not in lt]
    nd = [d for d in di_ms if d["id"] not in ld]
    L += ["### Non collegate (prime 25 per fonte)", ""]
    L += ["- TE %s %s: %s – %s (%s)" % (t["id"], t.get("inizio_utc", "")[:16], t["g1"], t["g2"], t["slug_te"]) for t in nt[:25]]
    L += ["- diretta %s %s: %s – %s (%s)" % (d["id"], d["inizio_utc"][:16], d["g1"], d["g2"], d["torneo"][:40]) for d in nd[:25]]
    # copertura diretta
    L += ["", "## Copertura diretta.it (% partite con il mercato)", "",
          "| Bookmaker | vincente match | vincente 1° set | vincente 2° set | totale game match | totale game 1° set | handicap game match | totale set | handicap set |",
          "|---|---|---|---|---|---|---|---|---|"]
    keys = [("vincente", "match"), ("vincente", "set1"), ("vincente", "set2"), ("totale_game", "match"), ("totale_game", "set1"),
            ("handicap_game", "match"), ("totale_set", "match"), ("handicap_set", "match")]
    cov = collections.defaultdict(set)
    lines = collections.defaultdict(list)
    for d in di_ms:
        per_mk = collections.defaultdict(set)
        for o in d["odds"]:
            cov[(o["bookmaker"], o["mercato"], o["periodo"])].add(d["id"])
            if o["mercato"] in ("totale_game", "handicap_game") and o["periodo"] == "match":
                per_mk[(o["bookmaker"], o["mercato"])].add(o["linea"])
        for k, v in per_mk.items():
            lines[k].append(len(v))
    books = sorted({k[0] for k in cov}, key=lambda b: -len(cov[(b, "vincente", "match")]))
    n = len(di_ms)
    for b in books:
        L.append("| %s | %s |" % (b, " | ".join(pct(len(cov[(b, mk, sc)]), n) for mk, sc in keys)))
    L += ["", "Linee per partita (media) totale game / handicap game, match:", ""]
    for b in books:
        a, h = lines.get((b, "totale_game"), []), lines.get((b, "handicap_game"), [])
        if a or h:
            L.append("- %s: %.1f / %.1f" % (b, sum(a) / len(a) if a else 0, sum(h) / len(h) if h else 0))
    L += ["", "Statistiche presenti: %s; punto per punto presente: %s" % (
        pct(sum(1 for d in di_ms if d["stats"]), n), pct(sum(1 for d in di_ms if d["pbp"]), n))]
    # copertura TE
    tcov = collections.defaultdict(set)
    after = 0
    for t in te_ms:
        for o in t["odds"]:
            tcov[(o["bookmaker"], o["mercato"])].add(t["id"])
            after += o["dopo_inizio"]
    L += ["", "## Copertura TennisExplorer (% partite)", "",
          "| Bookmaker | vincente | totale game | handicap game | totale set | handicap set |", "|---|---|---|---|---|---|"]
    nt_ = len(te_ms)
    for b in sorted({k[0] for k in tcov}, key=lambda b: -len(tcov[(b, "vincente")])):
        L.append("| %s | %s |" % (b, " | ".join(pct(len(tcov[(b, mk)]), nt_) for mk in
                                                ("vincente", "totale_game", "handicap_game", "totale_set", "handicap_set"))))
    L += ["", "Quote TE con orario dopo l'inizio (escluse dalle chiusure): %d" % after]
    # confronti
    tm = {t["id"]: t for t in te_ms}
    dm = {d["id"]: d for d in di_ms}

    def ml(odds, book, src):
        out = {}
        for o in odds:
            if o["bookmaker"] == book and o["mercato"] == "vincente" and o["periodo"] == "match":
                out[o["lato"]] = o
        return out

    L += ["", "## Stesso bookmaker sulle due fonti (vincente match, partite collegate)", ""]
    for tb, db in TE_DI_BOOK.items():
        eq_c, eq_o, tot, diffs = 0, 0, 0, []
        for l in links:
            a, b = ml(tm[l["te_id"]]["odds"], tb, "te"), ml(dm[l["diretta_id"]]["odds"], db, "di")
            if "1" not in a or "2" not in a or "1" not in b or "2" not in b:
                continue
            s1, s2 = ("1", "2") if not l["invertiti"] else ("2", "1")
            if a["1"]["dopo_inizio"] or a["2"]["dopo_inizio"]:
                continue
            tot += 1
            ca = (a["1"]["chiusura"], a["2"]["chiusura"])
            cb = (b[s1]["chiusura"], b[s2]["chiusura"])
            eq_c += ca == cb
            eq_o += (a["1"]["apertura"], a["2"]["apertura"]) == (b[s1]["apertura"], b[s2]["apertura"])
            diffs += [abs(x - y) for x, y in zip(ca, cb) if x and y]
        L.append("- %s (TE) / %s (diretta): %d partite; chiusura identica %s, apertura identica %s, diff. media chiusura %.3f" % (
            tb, db, tot, pct(eq_c, tot), pct(eq_o, tot), (sum(diffs) / len(diffs)) if diffs else 0))
    # cloni
    L += ["", "## Gruppo GoldBet / Lottomatica / BetflagIT / Planetwin365", ""]
    tot, same = 0, 0
    same_line = 0
    for d in di_ms:
        vals = {}
        tg = {}
        for o in d["odds"]:
            if o["bookmaker"] in CLONI and o["mercato"] == "vincente" and o["periodo"] == "match":
                vals.setdefault(o["bookmaker"], {})[o["lato"]] = (o["apertura"], o["chiusura"])
            if o["bookmaker"] in CLONI and o["mercato"] == "totale_game" and o["periodo"] == "match":
                tg.setdefault(o["bookmaker"], set()).add((o["linea"], o["lato"], o["chiusura"]))
        if len(vals) >= 2:
            tot += 1
            same += len({json.dumps(v, sort_keys=True) for v in vals.values()}) == 1
            same_line += len({json.dumps(sorted(v)) for v in tg.values()}) == 1 if len(tg) >= 2 else 0
    L.append("- Partite con almeno 2 del gruppo: %d; vincente identico (apertura e chiusura) in %s; totale game identico in %s" % (
        tot, pct(same, tot), pct(same_line, tot)))
    # ritiri
    L += ["", "## Ritiri e walkover", ""]
    L.append("- TE: %d partite segnate (%s)" % (sum(1 for t in te_ms if t["ritiro_wo"]),
                                                ", ".join(sorted({t["ritiro_wo"] for t in te_ms if t["ritiro_wo"]}))))
    L.append("- diretta: %s" % dict(collections.Counter(d["ritiro_wo"] for d in di_ms if d["ritiro_wo"])))
    both = [(tm[l["te_id"]]["ritiro_wo"] or "-", dm[l["diretta_id"]]["ritiro_wo"] or "-") for l in links
            if tm[l["te_id"]]["ritiro_wo"] or dm[l["diretta_id"]]["ritiro_wo"]]
    L.append("- Partite collegate con ritiro/walkover in almeno una fonte: %d %s" % (len(both), both[:15]))
    if dubbi:
        L += ["", "## Giocatori dubbi", ""] + ["- " + x for x in dubbi[:40]]
    if te_err or di_err:
        L += ["", "## Errori (primi 20)", ""] + ["- " + e for e in (te_err + di_err)[:20]]
    L += ["", "## Pagine giorno TE", "", ", ".join("%s %s:%s" % k for k in te_days[:70]),
          "", "## Registro", "", "```"] + LOG[-50:] + ["```"]
    return "\n".join(L)


# =====================================================================
def read_csv_gz(p):
    if not p.exists():
        return []
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def di_from_csv():
    """Ricostruisce le partite diretta di un mese gia' scaricato dai CSV (per rifare solo TennisExplorer)."""
    base = pathlib.Path("data/diretta") / MESE
    ms = {r["id"]: dict(r, odds=[], stats=[], pbp=[]) for r in read_csv_gz(base / "matches.csv.gz")}
    for r in read_csv_gz(base / "odds_summary.csv.gz"):
        if r["match_id"] in ms:
            for k in ("apertura", "chiusura", "linea"):
                r[k] = fnum(r[k]) if r[k] != "" else ""
            r["attiva"] = int(r.get("attiva") or 0)
            ms[r["match_id"]]["odds"].append(r)
    for r in read_csv_gz(base / "stats.csv.gz"):
        if r["match_id"] in ms:
            ms[r["match_id"]]["stats"].append(r)
    tb = {}
    for r in read_csv_gz(base / "pbp_tiebreak.csv.gz"):
        tb.setdefault((r["match_id"], r["set"]), []).append(r)
    for r in read_csv_gz(base / "pbp.csv.gz"):
        if r["match_id"] not in ms:
            continue
        ms[r["match_id"]]["pbp"].append({k: r[k] for k in ("match_id", "set", "game", "game_g1", "game_g2", "serve", "vince",
                                                          "break_subito", "punti")})
        if r.get("tiebreak") == "1":
            for p in sorted(tb.get((r["match_id"], r["set"]), []), key=lambda x: int(x["punto"])):
                ms[r["match_id"]]["pbp"].append({"match_id": r["match_id"], "set": r["set"], "game": "", "game_g1": p["punti_g1"],
                                                 "game_g2": p["punti_g2"], "serve": p["serve"], "vince": p["vince"],
                                                 "break_subito": p["perso_al_servizio"], "punti": ""})
    for m in ms.values():
        m["turno"] = m.get("turno_diretta") or m.get("turno", "")
        m.pop("te_id", None)
    return ms


def te_attempts(add=False):
    p = WORK / "te_tentativi.txt"
    n = int(p.read_text()) if p.exists() else 0
    if add:
        n += 1
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(n))
    return n


def run_month(te_tour, di_tour):
    """Ritorna True se il mese e' completo."""
    log("===== %s =====" % MESE)
    done_txt = done_path().read_text(encoding="utf-8") if done_path().exists() else ""
    m_di = re.search(r"diretta (\d+)", done_txt)
    m_te = re.search(r"TE (\d+)", done_txt)
    m_lk = re.search(r"collegate (\d+)", done_txt)
    te_missing = bool(m_di and m_te and int(m_di.group(1)) > 50 and (
        int(m_te.group(1)) < TE_MIN_QUOTA * int(m_di.group(1))
        or (m_lk and int(m_lk.group(1)) < TE_MIN_QUOTA * int(m_di.group(1)))))
    solo_te = False
    if ("v%d" % TE_VERSION) in done_txt and os.environ.get("FORZA") != "1" and not os.environ.get("SOLO_USCITE"):
        if te_missing and ("TE mancante" not in done_txt or os.environ.get("RIPROVA_TE") == "1"):
            solo_te = True
            log("%s: TennisExplorer mancante, lo riscarico (diretta resta quella gia' salvata)" % MESE)
        else:
            log("%s gia' completo: salto" % MESE)
            return True
    te_done = {k: v for k, v in load_jsonl(WORK / "te.jsonl").items() if v.get("v") == TE_VERSION and v.get("g1")}
    di_done = di_from_csv() if solo_te else load_jsonl(WORK / "diretta.jsonl")
    te_err, di_err, te_days = [], [], []
    # --- elenco partite TE
    todo_te = []
    day = MONTH_START.date()
    while day < MONTH_END.date() and not os.environ.get("SOLO_USCITE") and not BLOCKED:
        for tour in ("atp", "wta"):
            st, ms = te_day(tour, day)
            keep = [m for m in ms if (m["slug_te"], m["anno"], m["circuito"]) in te_tour]
            te_days.append((day.isoformat()[5:], tour, len(keep)))
            if st != 200:
                te_err.append("TE giorno %s %s: HTTP %s" % (day, tour, st))
            todo_te += [m for m in keep if m["id"] not in te_done]
            te_pause()
        day += datetime.timedelta(days=1)
    log("TE: %d partite da scaricare (%d gia' fatte)" % (len(todo_te), len(te_done)))
    # --- elenco partite diretta
    todo_di = []
    for trow in ([] if (os.environ.get("SOLO_USCITE") or solo_te) else di_tour):
        try:
            start = datetime.date.fromisoformat(trow["inizio"])
        except ValueError:
            continue
        if not (MONTH_START.date() - datetime.timedelta(days=21) <= start < MONTH_END.date()):
            continue
        st, ms = di_list(trow)
        pause()
        if st != 200:
            di_err.append("diretta %s: HTTP %s" % (trow["url_diretta"], st))
        todo_di += [(r, trow) for r in ms if r["AA"] not in di_done]
    seen = set()
    todo_di = [(r, t) for r, t in todo_di if not (r["AA"] in seen or seen.add(r["AA"]))]
    log("diretta: %d partite da scaricare (%d gia' fatte)" % (len(todo_di), len(di_done)))
    # --- scarico, alternando le fonti
    i = j = 0
    while (i < len(todo_te) or j < len(todo_di)) and time_left() and not (BLOCKED and BLOCCO_ORE > 0):
        if i < len(todo_te):
            meta = todo_te[i]
            i += 1
            try:
                m = te_match(meta["id"], meta)
                if "errore" in m:
                    te_err.append("TE %s: %s" % (meta["id"], m["errore"]))
                else:
                    te_done[m["id"]] = m
                    append_jsonl(WORK / "te.jsonl", m)
            except Exception as e:
                te_err.append("TE %s: %s" % (meta["id"], e))
            te_pause() if j >= len(todo_di) else pause()
        if j < len(todo_di):
            r, trow = todo_di[j]
            j += 1
            try:
                m = di_match(r, trow)
                di_done[m["id"]] = m
                append_jsonl(WORK / "diretta.jsonl", m)
            except Exception as e:
                di_err.append("diretta %s: %s" % (r.get("AA"), e))
    complete = not (i < len(todo_te) or j < len(todo_di)) and not any("giorno" in e for e in te_err) \
        and not any("HTTP" in e for e in di_err) and not os.environ.get("SOLO_USCITE")
    # controllo: TennisExplorer deve avere almeno meta' delle partite diretta
    te_flag = ""
    n_di_all = len(di_done)
    if BLOCKED:
        complete = False
    n_link_est = sum(1 for t in te_done.values() if t.get("g1"))
    if complete and n_di_all > 50 and n_link_est < TE_MIN_QUOTA * n_di_all:
        n_try = te_attempts(add=True)
        if n_try >= TE_TENTATIVI:
            te_flag = " TE mancante (%d tentativi)" % n_try
            log("%s: TennisExplorer ancora scarso (%d contro %d diretta) dopo %d tentativi: segno 'TE mancante'" % (
                MESE, len(te_done), n_di_all, n_try))
        else:
            complete = False
            log("%s: TennisExplorer scarso (%d contro %d diretta), tentativo %d di %d: %s" % (
                MESE, len(te_done), n_di_all, n_try, TE_TENTATIVI,
                "pausa di %g ore" % BLOCCO_ORE if BLOCCO_ORE > 0 else "aspetto 40 minuti e riprovo"))
            if BLOCCO_ORE > 0:
                te_blocked("%s: TE scarso (%d contro %d diretta)" % (MESE, len(te_done), n_di_all))
            elif time_left(60):
                time.sleep(40 * 60)
                RETRY.append(MESE)
    if i < len(todo_te) or j < len(todo_di):
        log("TEMPO FINITO: restano %d TE e %d diretta. Rilanciare lo script: riprende da qui." % (len(todo_te) - i, len(todo_di) - j))
    for m in di_done.values():
        # qualificazione: solo dal nome del torneo diretta (la versione ricaricata dai CSV aveva "0" testo = vero)
        m["qualificazione"] = int("qualific" in (m.get("torneo") or m.get("_stage") or "").lower())
        m.setdefault("ritiro_wo", {"8": "ritiro", "9": "walkover"}.get(m.get("stato_dettaglio", ""), ""))
    links_pre = None
    te_ms = sorted(te_done.values(), key=lambda m: m.get("inizio_utc", ""))
    di_ms = sorted(di_done.values(), key=lambda m: m.get("inizio_utc", ""))
    # --- uscite
    links = link(te_ms, di_ms)
    tm = {t["id"]: t for t in te_ms}
    for t in te_ms:
        t.setdefault("qualificazione", int("qualif" in (t.get("turno") or "").lower()))
    for d in di_ms:
        d["turno_diretta"] = d.get("turno_diretta", d.get("turno", ""))
        d["te_id"] = ""
    dmap = {d["id"]: d for d in di_ms}
    for l in links:
        d, t = dmap[l["diretta_id"]], tm[l["te_id"]]
        d["te_id"] = t["id"]
        if t.get("turno"):
            d["turno"] = t["turno"]
        t["qualificazione"] = d["qualificazione"]
    n_pl, dubbi = build_players(te_ms, di_ms, links)
    te_cols = ["id", "slug_te", "anno", "circuito", "inizio_utc", "turno", "superficie_te", "g1", "g1_te", "g2", "g2_te",
               "set_g1", "set_g2", "punteggio", "n_set", "ritiro_wo", "qualificazione"]
    write_csv_gz(pathlib.Path("data/te") / MESE / "matches.csv.gz", te_cols, te_ms)
    write_csv_gz(pathlib.Path("data/te") / MESE / "odds_summary.csv.gz",
                 ["match_id", "bookmaker", "mercato", "periodo", "linea", "lato", "apertura", "apertura_utc", "chiusura",
                  "chiusura_utc", "dopo_inizio", "mosso", "testo_apertura", "testo_chiusura"],
                 [o for m in te_ms for o in m["odds"]])
    di_cols = ["id", "te_id", "torneo", "anno", "circuito", "livello", "slug_te", "inizio_utc", "turno", "turno_diretta", "g1", "g1_id", "g1_slug",
               "g2", "g2_id", "g2_slug", "set_g1", "set_g2", "punteggio", "vincitore", "stato", "stato_dettaglio",
               "superficie", "qualificazione", "ritiro_wo", "quote_esito"]
    base = pathlib.Path("data/diretta") / MESE
    write_csv_gz(base / "matches.csv.gz", di_cols, di_ms)
    write_csv_gz(base / "odds_summary.csv.gz", ["match_id", "bookmaker", "mercato", "periodo", "linea", "lato",
                                                 "apertura", "chiusura", "attiva", "esito"], [o for m in di_ms for o in m["odds"]])
    write_csv_gz(base / "stats.csv.gz", ["match_id", "periodo", "sezione", "voce", "g1", "g2"], [o for m in di_ms for o in m["stats"]])
    games_all, tb_all = [], []
    for m in di_ms:
        g, t = split_pbp(m.get("pbp") or [])
        games_all += g
        tb_all += t
    write_csv_gz(base / "pbp.csv.gz", ["match_id", "set", "game", "game_g1", "game_g2", "serve", "vince", "break_subito",
                                       "tiebreak", "punti"], games_all)
    write_csv_gz(base / "pbp_tiebreak.csv.gz", ["match_id", "set", "punto", "punti_g1", "punti_g2", "serve", "vince",
                                                "perso_al_servizio"], tb_all)
    lp = pathlib.Path("data/links") / ("%s.csv" % MESE)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["te_id", "diretta_id", "invertiti", "diff_inizio_min", "te_g1", "te_g2", "di_g1", "di_g2"])
        w.writeheader()
        w.writerows(links)
    rp = pathlib.Path("data/reports/mese") / ("%s.md" % MESE)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(report(te_ms, di_ms, links, te_err, di_err, n_pl, dubbi, te_days), encoding="utf-8")
    if complete:
        done_path().parent.mkdir(parents=True, exist_ok=True)
        done_path().write_text("v%d completo%s %s: TE %d, diretta %d, collegate %d\n" % (
            TE_VERSION, te_flag, datetime.datetime.now(UTC).isoformat()[:16], len(te_ms), len(di_ms), len(links)), encoding="utf-8")
        if os.environ.get("TIENI_LAVORO") != "1":
            for f in list(WORK.glob("*.jsonl*")) + list(WORK.glob("te_tentativi.txt")):
                f.unlink()   # i dati sono gia' nei CSV del mese; il lavoro serviva solo per riprendere
    log("Fatto %s: TE %d, diretta %d, collegate %d, completo %s" % (MESE, len(te_ms), len(di_ms), len(links), complete))
    return complete


def te_check():
    """Una richiesta di prova a TennisExplorer: scrive l'esito in data/reports/te_stato.md. False se bloccato."""
    day = (datetime.datetime.now(UTC) - datetime.timedelta(days=30)).date()
    url = "%s/results/?type=atp-single&year=%d&month=%d&day=%d" % (TE, day.year, day.month, day.day)
    st, html = http_get(url, attempts=1)
    ok = st == 200 and ("match-detail" in (html or "") or ("result" in (html or "") and len(html or "") >= 20000))
    title = re.search(r"<title>(.*?)</title>", html or "", re.S)
    line = "| %s | %s | %d | %s | %s | %s |" % (
        datetime.datetime.now(UTC).strftime("%Y-%m-%d %H:%M"), st, len(html or ""), "ok" if ok else "BLOCCATO?",
        strip(title.group(1))[:60] if title else "", "" if ok else strip(html or "")[:120].replace("|", "/"))
    p = pathlib.Path("data/reports/te_stato.md")
    old = p.read_text(encoding="utf-8").splitlines()[6:] if p.exists() else []
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(["# TennisExplorer – prove di accesso da GitHub", "",
                             "Una prova all'inizio di ogni esecuzione lenta (pagina risultati di 30 giorni fa).", "",
                             "| Ora UTC | HTTP | caratteri | esito | titolo pagina | inizio del testo se bloccato |",
                             "|---|---|---|---|---|---|", line] + old[:200]) + "\n", encoding="utf-8")
    log("Prova TennisExplorer: HTTP %s, %d caratteri, %s" % (st, len(html or ""), "ok" if ok else "BLOCCATO?"))
    if not ok:
        te_blocked("prova iniziale: HTTP %s, %d caratteri" % (st, len(html or "")))
    return ok


def write_summary():
    """Tabella mese per mese da data/done (TE, diretta, collegate, stato)."""
    rows = []
    for p in sorted(pathlib.Path("data/done").glob("*.txt"), reverse=True):
        t = p.read_text(encoding="utf-8")
        g = lambda k: (re.search(k + r" (\d+)", t) or [None, "-"])[1]
        stato = "TE mancante" if "TE mancante" in t else ("ok" if ("v%d" % TE_VERSION) in t else "vecchia versione")
        te, di = g("TE"), g("diretta")
        if stato == "ok" and di.isdigit() and int(di) > 50 and te.isdigit() and int(te) < TE_MIN_QUOTA * int(di):
            stato = "da rifare (TE)"
        rows.append("| %s | %s | %s | %s | %s |" % (p.stem, te, di, g("collegate"), stato))
    out = ["# Storico tennis – riepilogo per mese", "",
           "Aggiornato: %s UTC" % datetime.datetime.now(UTC).strftime("%Y-%m-%d %H:%M"), "",
           "| Mese | TennisExplorer | diretta | collegate | stato |", "|---|---|---|---|---|"] + rows
    p = pathlib.Path("data/reports/riepilogo_storico.md")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def main():
    te_tour, di_tour = load_tournaments()
    st, html = http_get(DI + "/tennis/")
    mm = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if mm:
        SIGN["v"] = mm.group(1)
    left = []
    if BLOCCO_ORE > 0 and PAUSA_FILE.exists():
        until = PAUSA_FILE.read_text(encoding="utf-8").split(" ", 1)[0]
        if datetime.datetime.now(UTC).isoformat()[:16] < until:
            log("TennisExplorer in pausa fino alle %s UTC: esco" % until)
            write_summary()
            return
        PAUSA_FILE.unlink()
    if BLOCCO_ORE > 0 and not te_check():
        write_summary()
        return
    worked = 0
    for m in month_list():
        set_month(m)
        if not time_left() or BLOCKED or (MAX_MESI and worked >= MAX_MESI):
            left.append(m)
            continue
        before = done_path().read_text(encoding="utf-8") if done_path().exists() else ""
        done = run_month(te_tour, di_tour)
        after = done_path().read_text(encoding="utf-8") if done_path().exists() else ""
        if before != after or not done:
            worked += 1
        while not done and RETRY and RETRY[-1] == m and time_left(30):
            RETRY.pop()
            done = run_month(te_tour, di_tour)      # nuovo tentativo dopo l'attesa
        if not done:
            left.append(m)
    log("Mesi da completare: %s" % (", ".join(left) or "nessuno"))
    write_summary()
    gho = os.environ.get("GITHUB_OUTPUT")
    if gho:
        with open(gho, "a") as f:
            f.write("restano=%d\n" % len(left))


if __name__ == "__main__":
    main()
