#!/usr/bin/env python3
"""Bot Telegram del tennis: registro unico delle giocate e contabilita' per mercato.

Usato da:
  - prematch.py: pulsanti [✅ Giocata] [❌ Saltata] sotto gli avvisi TN_APERTURA e TN_UNDER, con la puntata
    suggerita (percentuale fissa della cassa, tetto di esposizione 8%) e il controllo delle pause;
  - live.py (sempre attivo): legge i messaggi del bot (pulsanti, risposte "book quota importo", comandi),
    scrive il registro, chiude gli esiti, manda i resoconti.

File (cartella data/registro/):
  registro_tennis.csv registro completo; copia con le sole colonne comuni in giocate_tutte.csv (radice del repo)
  bot_stato.json      offset di Telegram, giocate in attesa di risposta, ultimi resoconti, pause
  cassa.json          cassa impostata con /cassa (se non e' configurata una cassa esterna)
Secret: TELEGRAM_TOKEN_TENNIS, TELEGRAM_CHAT_ID_TENNIS. Opzioni: CASSA_URL, ALTRE_GIOCATE_URL (vedi sotto).
"""
import csv
import datetime
import io
import json
import os
import pathlib
import re
import subprocess
import urllib.parse
import urllib.request

UTC = datetime.timezone.utc
try:
    from zoneinfo import ZoneInfo
    ITA = ZoneInfo("Europe/Rome")
except Exception:  # pragma: no cover
    ITA = UTC

TOKEN = os.environ.get("TELEGRAM_TOKEN_TENNIS", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID_TENNIS", "").strip()
REG = pathlib.Path("data/registro")
GIOCATE = REG / "registro_tennis.csv"      # registro completo (con colonne tecniche)
COMUNE = pathlib.Path("giocate_tutte.csv")  # copia nella radice con le colonne comuni (letta dal bot di Alex-mobile)
STATO = REG / "bot_stato.json"
CASSA = REG / "cassa.json"
# Cassa unica e giocate degli altri mercati (repo Alex-mobile): indirizzi "raw" di GitHub, se concordati.
CASSA_URL = os.environ.get("CASSA_URL", "").strip()
ALTRE_GIOCATE_URL = os.environ.get("ALTRE_GIOCATE_URL", "").strip()

MERCATI = {
    "TN_APERTURA": {"nome": "Tennis aperture", "posta": 0.005, "modalita": "REALE"},
    "TN_UNDER": {"nome": "Tennis under game", "posta": 0.0025, "modalita": "REALE"},
    "TN_LIVE": {"nome": "Tennis live", "posta": 0.0, "modalita": "FINTA"},
}
CODICI = {"AP": "TN_APERTURA", "UN": "TN_UNDER", "LV": "TN_LIVE"}
TETTO_ESPOSIZIONE = 0.08
STOP_MIN_GIOCATE = 50
STOP_ROI = -0.15
STOP_CASSA = -0.25
COMUNI = ["data", "mercato", "evento", "selezione", "book", "quota_avviso", "quota_presa", "importo", "modalita",
          "ora_giocata_utc", "p_modello", "valore", "quota_riferimento", "esito", "profitto"]
COLONNE = COMUNI + [
           # colonne tecniche (solo tennis)
           "id_evento", "lato", "linea", "puntata_suggerita", "torneo", "inizio_utc", "note"]


def now():
    return datetime.datetime.now(UTC)


def fnum(x):
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ Telegram
def api(method, params, timeout=40):
    if not TOKEN:
        return None
    data = json.dumps(params).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/%s" % (TOKEN, method), data,
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            obj = json.loads(r.read().decode())
            return obj.get("result") if obj.get("ok") else None
    except Exception as e:
        print("telegram %s: %s" % (method, e), flush=True)
        return None


def send(text, buttons=None, reply_to=None, force_reply=False):
    if not (TOKEN and CHAT):
        return None
    p = {"chat_id": CHAT, "text": text, "disable_web_page_preview": True}
    if buttons:
        p["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
    if force_reply:
        p["reply_markup"] = {"force_reply": True, "input_field_placeholder": "book quota importo"}
    if reply_to:
        p["reply_to_message_id"] = reply_to
    r = api("sendMessage", p)
    return r.get("message_id") if r else None


def play_buttons(code, ref):
    """ref = dati compatti (max ~50 caratteri): id partita, lato/linea, quota, probabilita'."""
    return [[("✅ Giocata", "G|%s|%s" % (code, ref)), ("❌ Saltata", "S|%s|%s" % (code, ref))]]


# ------------------------------------------------------------------ file
def load_json(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def read_rows(text=None):
    if text is None:
        if not GIOCATE.exists():
            return []
        text = GIOCATE.read_text(encoding="utf-8")
    return list(csv.DictReader(io.StringIO(text)))


def write_rows(rows):
    REG.mkdir(parents=True, exist_ok=True)
    with open(GIOCATE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLONNE, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    with open(COMUNE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COMUNI, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def from_origin(path):
    """Contenuto di un file del repo come e' su GitHub adesso (per prematch, che gira in un'altra macchina)."""
    try:
        subprocess.run(["git", "fetch", "-q", "origin", "main"], capture_output=True, timeout=60)
        r = subprocess.run(["git", "show", "origin/main:%s" % path], capture_output=True, text=True, timeout=30)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def fetch_url(url):
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:
        return None


# ------------------------------------------------------------------ cassa ed esposizione
def cassa(remote=False):
    """Cassa attuale: esterna (CASSA_URL, cassa unica di tutti i mercati) oppure quella impostata qui con /cassa."""
    if CASSA_URL:
        txt = fetch_url(CASSA_URL)
        try:
            obj = json.loads(txt)
            v = fnum(obj.get("cassa") if isinstance(obj, dict) else obj)
            if v:
                return v
        except Exception:
            pass
    obj = json.loads(from_origin(str(CASSA)) or "{}") if remote else load_json(CASSA, {})
    v = fnum(obj.get("attuale") or obj.get("iniziale"))
    return v


def open_exposure(rows):
    tot = sum(fnum(r.get("importo")) or 0 for r in rows if r.get("modalita") == "REALE" and not r.get("esito"))
    if ALTRE_GIOCATE_URL:
        txt = fetch_url(ALTRE_GIOCATE_URL)
        if txt:
            tot += sum(fnum(r.get("importo")) or 0 for r in read_rows(txt)
                       if r.get("modalita") == "REALE" and not r.get("esito"))
    return tot


def stake_text(code, remote=True):
    """Riga della puntata suggerita da mettere nell'avviso (prematch). Ritorna (testo, euro, in_pausa)."""
    m = MERCATI[code]
    st = json.loads(from_origin(str(STATO)) or "{}") if remote else load_json(STATO, {})
    pausa = st.get("pausa", {})
    if pausa.get("TUTTO") or pausa.get(code):
        return "⏸ Mercato in pausa (revisione con la chat di analisi): niente giocata vera", 0, True
    if m["modalita"] != "REALE" or not m["posta"]:
        return "Solo giocata finta", 0, False
    c = cassa(remote=remote)
    if not c:
        return "Puntata: %.2g%% della cassa (cassa non impostata: /cassa)" % (m["posta"] * 100), 0, False
    eur = round(c * m["posta"])
    rows = read_rows(from_origin(str(GIOCATE)) or "") if remote else read_rows()
    aperto = open_exposure(rows)
    limite = TETTO_ESPOSIZIONE * c
    note = ""
    if aperto + eur > limite:
        nuovo = max(0, round(limite - aperto))
        note = " (ridotta da %d €: esposizione aperta %d € su tetto %d €)" % (eur, aperto, limite)
        eur = nuovo
    return "Puntata: %d € (%.2g%% cassa)%s" % (eur, m["posta"] * 100, note), eur, False


# ------------------------------------------------------------------ lettura messaggi (in live.py)
def parse_play(text):
    """'sisal 1.55 10' -> (book, quota, importo). Accetta virgole e l'euro."""
    t = (text or "").replace("€", " ").replace(",", ".").strip()
    m = re.match(r"^\s*([A-Za-z][\w./+-]*(?:\s+[A-Za-z][\w./+-]*)?)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s*$", t)
    if not m:
        return None
    q, imp = float(m.group(2)), float(m.group(3))
    if not (1.01 <= q <= 100 and 0 < imp <= 100000):
        return None
    return m.group(1).strip(), q, imp


def meta_from(code, ref, msg_text):
    """Ricostruisce partita/selezione dall'avviso (testo del messaggio) e dai dati del pulsante."""
    parts = ref.split("|")
    lines = [l for l in (msg_text or "").splitlines() if l.strip()]
    partita = next((l for l in lines if " – " in l and not l.startswith(("📈", "📉", "🎾"))), "")
    torneo = next((l for l in lines if "SINGOLARE" in l.upper()), "")
    g = [x.strip() for x in partita.split(" – ")] if " – " in partita else ["", ""]
    meta = {"mercato": CODICI.get(code, code), "evento": partita, "torneo": torneo, "id_evento": parts[0] if parts else ""}
    if code == "AP" and len(parts) >= 4:
        side = parts[1]
        meta.update({"lato": side, "selezione": g[0] if side == "1" else g[1],
                     "quota_avviso": int(parts[2]) / 100, "p_modello": int(parts[3]) / 1000})
    elif code == "UN" and len(parts) >= 4:
        meta.update({"linea": int(parts[1]) / 10, "selezione": "Under %.1f game" % (int(parts[1]) / 10),
                     "quota_avviso": int(parts[2]) / 100, "p_modello": int(parts[3]) / 1000})
    mm = re.search(r"Inizio: (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", msg_text or "")
    if mm:
        meta["inizio_utc"] = mm.group(1).replace(" ", "T") + ":00+00:00"
    mm = re.search(r"Puntata: (\d+) €", msg_text or "")
    if mm:
        meta["puntata_suggerita"] = mm.group(1)
    return meta


def handle_updates(log=print):
    """Legge i messaggi nuovi del bot. Ritorna True se il registro e' cambiato (da salvare subito)."""
    if not (TOKEN and CHAT):
        return False
    st = load_json(STATO, {})
    created = False
    if not COMUNE.exists():  # il file comune esiste da subito (anche vuoto), cosi' il bot di Alex-mobile lo trova
        write_rows(read_rows())
        created = True
    ups = api("getUpdates", {"offset": st.get("offset", 0), "timeout": 0,
                             "allowed_updates": ["message", "callback_query"]}, timeout=20) or []
    changed = created
    for u in ups:
        st["offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        msg = u.get("message")
        if cq:
            if str((cq.get("message") or {}).get("chat", {}).get("id")) != CHAT:
                continue
            api("answerCallbackQuery", {"callback_query_id": cq["id"]})
            data = cq.get("data") or ""
            kind, code, ref = (data.split("|", 2) + ["", ""])[:3]
            orig = cq.get("message") or {}
            meta = meta_from(code, ref, orig.get("text"))
            if kind == "G":
                mid = send("✍️ %s – %s\nScrivi in risposta: book quota importo\n(es. sisal 1.55 10)" % (
                    meta.get("evento"), meta.get("selezione")), reply_to=orig.get("message_id"), force_reply=True)
                if mid:
                    st.setdefault("attesa", {})[str(mid)] = meta
            elif kind == "S":
                api("editMessageReplyMarkup", {"chat_id": CHAT, "message_id": orig.get("message_id"),
                                               "reply_markup": {"inline_keyboard": [[{"text": "❌ saltata", "callback_data": "X"}]]}})
            continue
        if not msg or str(msg.get("chat", {}).get("id")) != CHAT:
            continue
        text = (msg.get("text") or "").strip()
        rep = msg.get("reply_to_message") or {}
        if str(rep.get("message_id")) in st.get("attesa", {}):
            meta = st["attesa"][str(rep["message_id"])]
            p = parse_play(text)
            if not p:
                send("Non ho capito. Scrivi: book quota importo (es. sisal 1.55 10)", reply_to=msg["message_id"],
                     force_reply=True)
                continue
            book, q, imp = p
            rows = read_rows()
            m = MERCATI.get(meta["mercato"], {})
            row = {k: meta.get(k, "") for k in COLONNE}
            row.update({"data": now().astimezone(ITA).date().isoformat(), "book": book, "quota_presa": q, "importo": imp,
                        "modalita": m.get("modalita", "REALE"), "ora_giocata_utc": now().isoformat()[:19],
                        "valore": round(q * meta["p_modello"], 4) if meta.get("p_modello") else ""})
            rows.append(row)
            write_rows(rows)
            del st["attesa"][str(rep["message_id"])]
            changed = True
            send("✅ Registrata: %s · %s · %s %.2f · %g €%s" % (
                meta.get("evento"), meta.get("selezione"), book, q, imp,
                "" if not meta.get("quota_avviso") or q >= meta["quota_avviso"] else
                "\n⚠️ quota presa sotto quella dell'avviso (%.2f)" % meta["quota_avviso"]))
            continue
        if text.startswith("/"):
            changed |= command(text, st, log)
    if ups:
        save_json(STATO, st)
    return changed


def command(text, st, log):
    cmd, *args = text.split()
    cmd = cmd.split("@")[0].lower()
    if cmd == "/cassa" and args:
        v = fnum(args[0])
        if not v or v <= 0:
            send("Uso: /cassa 1000")
            return False
        c = load_json(CASSA, {})
        c.update({"iniziale": c.get("iniziale") or v, "attuale": v, "massimo": max(v, fnum(c.get("massimo")) or 0),
                  "impostata": now().isoformat()[:16]})
        save_json(CASSA, c)
        send("💰 Cassa impostata: %g €%s" % (v, "\n(nota: e' configurata anche una cassa esterna, che ha la precedenza)"
                                              if CASSA_URL else ""))
        return True
    if cmd == "/stato":
        send(stato_text())
        return False
    if cmd == "/riprendi":
        st["pausa"] = {}
        send("▶️ Pause tolte: i mercati del tennis riprendono.")
        return True
    if cmd == "/esito" and len(args) >= 2:
        rows = read_rows()
        try:
            i = int(args[0]) - 1
            e = args[1].lower()
            assert e in ("vinta", "persa", "annullata", "rimborsata") and 0 <= i < len(rows)
        except Exception:
            send("Uso: /esito N vinta|persa|annullata|rimborsata (N = numero della riga in /aperte)")
            return False
        set_result(rows[i], e)
        write_rows(rows)
        send("Riga %d: %s (%s)" % (i + 1, e, rows[i]["profitto"]))
        return True
    if cmd == "/aperte":
        rows = read_rows()
        L = ["Giocate aperte:"] + ["%d) %s · %s · %s %s · %s €%s" % (i + 1, r["evento"], r["selezione"], r["book"], r["quota_presa"],
                                                                       r["importo"], " ❓" if r.get("note") else "")
                                   for i, r in enumerate(rows) if not r.get("esito")]
        send("\n".join(L) if len(L) > 1 else "Nessuna giocata aperta.")
        return False
    send("Comandi: /stato · /aperte · /cassa N · /esito N vinta|persa|annullata · /riprendi\n"
         "Per registrare una giocata: pulsante ✅ sotto l'avviso, poi 'book quota importo'.")
    return False


# ------------------------------------------------------------------ esiti
def set_result(r, esito):
    r["esito"] = esito
    q, imp = fnum(r.get("quota_presa")), fnum(r.get("importo")) or 0
    r["profitto"] = round(imp * (q - 1), 2) if esito == "vinta" and q else (-imp if esito == "persa" else 0)


def settle(mese, log=print):
    """Chiude gli esiti delle giocate aperte con i risultati di diretta.it (feed di ieri e di oggi) e aggiunge la quota
    di riferimento finale (chiusura Pinnacle dal prematch) per il CLV. Ritorna True se il registro e' cambiato."""
    rows = read_rows()
    todo = [r for r in rows if not r.get("esito") and r.get("id_evento")]
    need_ref = [r for r in rows if not r.get("quota_riferimento") and r.get("id_evento")]
    if not todo and not need_ref:
        return False
    recs = {}
    for d in (0, -1, -2):
        st_, txt = mese.http_get("%s/x/feed/f_2_%d_1_it_1" % (mese.DI, d), mese.feed_headers(), attempts=2)
        if st_ == 200:
            recs.update({r["AA"]: r for r in mese.parse_feed(txt)})
    changed = False
    for r in todo:
        x = recs.get(r["id_evento"])
        if not x or x.get("AB") != "3":
            continue
        ac = x.get("AC", "")
        if ac == "9":
            set_result(r, "annullata")
            r["note"] = "walkover"
        elif ac == "8":
            r["note"] = "ritiro: esito da verificare con le regole del book (/esito)"
            send("❓ Ritiro in %s (%s): controlla le regole di %s e chiudi con /esito." % (r["evento"], r["selezione"], r["book"]))
            r["esito"] = ""
            continue
        else:
            win = x.get("AS", "")
            if r["mercato"] == "TN_APERTURA" and win in ("1", "2"):
                set_result(r, "vinta" if win == r.get("lato") else "persa")
            elif r["mercato"] == "TN_UNDER":
                games = sum(int(x.get(k) or 0) for k in ("BA", "BB", "BC", "BD", "BE", "BF", "BG", "BH", "BI", "BJ"))
                ln = fnum(r.get("linea"))
                if ln and games:
                    set_result(r, "vinta" if games < ln else "persa")
                    r["note"] = "game totali %d" % games
        changed = True
    # quota di riferimento finale: chiusura Pinnacle registrata dal prematch a inizio partita
    if need_ref:
        txt = from_origin("data/prematch/giocate_aperture_chiusure.jsonl") or ""
        closes = {}
        for line in txt.splitlines():
            try:
                o = json.loads(line)
                closes[o["id"]] = o
            except Exception:
                pass
        for r in need_ref:
            c = closes.get(r["id_evento"])
            if not c:
                continue
            if r["mercato"] == "TN_APERTURA" and c.get("pinnacle_chiusura") and r.get("lato") in ("1", "2"):
                r["quota_riferimento"] = c["pinnacle_chiusura"][int(r["lato"]) - 1]
                changed = True
            elif r["mercato"] == "TN_UNDER" and (c.get("under") or {}).get("pinnacle_chiusura"):
                lines = c["under"]["pinnacle_chiusura"][0]
                ln = fnum(r.get("linea"))
                for l, o, u, mx in lines:
                    if ln is not None and l is not None and abs(l - ln) < 0.01:
                        r["quota_riferimento"] = u
                        changed = True
    if changed:
        write_rows(rows)
    return changed


# ------------------------------------------------------------------ resoconti
def summary(rows, only_real=True):
    out = {}
    for r in rows:
        if only_real and r.get("modalita") != "REALE":
            continue
        s = out.setdefault(r["mercato"], {"n": 0, "chiuse": 0, "importo": 0.0, "profitto": 0.0, "clv": [], "quote": []})
        s["n"] += 1
        q = fnum(r.get("quota_presa"))
        if q:
            s["quote"].append(q)
        ref = fnum(r.get("quota_riferimento"))
        if q and ref:
            s["clv"].append(q / ref - 1)
        if r.get("esito"):
            s["chiuse"] += 1
            s["importo"] += fnum(r.get("importo")) or 0
            s["profitto"] += fnum(r.get("profitto")) or 0
    return out


def stato_text():
    rows = read_rows()
    S = summary(rows)
    L = ["📊 Tennis – stato per mercato (giocate vere)"]
    if not S:
        L.append("Nessuna giocata vera registrata.")
    for k, s in S.items():
        roi = s["profitto"] / s["importo"] if s["importo"] else 0
        L.append("%s: %d giocate (%d chiuse) · puntato %.0f € · %+.2f € · %+.1f%% · CLV %s · quota media %s" % (
            k, s["n"], s["chiuse"], s["importo"], s["profitto"], roi * 100,
            "%+.1f%%" % (100 * sum(s["clv"]) / len(s["clv"])) if s["clv"] else "-",
            "%.2f" % (sum(s["quote"]) / len(s["quote"])) if s["quote"] else "-"))
    aperte = [r for r in rows if not r.get("esito")]
    L.append("Aperte: %d (%.0f €)" % (len(aperte), sum(fnum(r.get("importo")) or 0 for r in aperte if r.get("modalita") == "REALE")))
    c = cassa()
    if c:
        L.append("Cassa: %.0f €" % c)
    p = load_json(STATO, {}).get("pausa", {})
    if p:
        L.append("⏸ In pausa: %s" % ", ".join(p))
    return "\n".join(L)


def reports(log=print):
    """Resoconto del mattino (8:30) con gli esiti chiusi dall'ultimo, del lunedi' con il riepilogo, controllo degli stop.
    Ritorna True se lo stato e' cambiato."""
    st = load_json(STATO, {})
    t = now().astimezone(ITA)
    changed = False
    today = t.date().isoformat()
    rows = read_rows()
    if t.hour * 60 + t.minute >= 8 * 60 + 30 and st.get("mattino") != today:
        key = lambda r: "%s|%s|%s" % (r.get("id_evento"), r.get("book"), r.get("ora_giocata_utc"))
        new = [r for r in rows if r.get("esito") and key(r) not in st.get("comunicati", [])]
        if new:
            L = ["🎾 Esiti tennis"]
            by = {}
            for r in new:
                by.setdefault(r["mercato"], []).append(r)
            for k, rs in by.items():
                tot = sum(fnum(r.get("profitto")) or 0 for r in rs if r.get("modalita") == "REALE")
                L.append("\n%s (%+.2f €)" % (k, tot))
                L += ["%s %s · %s · %s %s" % ("✅" if r["esito"] == "vinta" else "❌" if r["esito"] == "persa" else "➖",
                                              r["evento"], r["selezione"], r["quota_presa"],
                                              ("%+.2f €" % fnum(r["profitto"])) if r.get("profitto") not in ("", None) else "")
                      for r in rs]
            send("\n".join(L))
            st.setdefault("comunicati", []).extend(key(r) for r in new)
            st["comunicati"] = st["comunicati"][-500:]
        st["mattino"] = today
        changed = True
        if t.weekday() == 0 and st.get("lunedi") != today:
            st["lunedi"] = today
            c = load_json(CASSA, {})
            if c.get("iniziale") and not CASSA_URL:
                prof = sum(fnum(r.get("profitto")) or 0 for r in rows if r.get("modalita") == "REALE" and r.get("esito"))
                c["attuale"] = round(fnum(c["iniziale"]) + prof, 2)
                c["massimo"] = max(fnum(c.get("massimo")) or 0, c["attuale"])
                save_json(CASSA, c)
            send("🗓 Riepilogo settimanale\n" + stato_text())
    # stop per mercato e generale
    S = summary(rows)
    pausa = st.setdefault("pausa", {})
    for k, s in S.items():
        if k not in pausa and s["chiuse"] >= STOP_MIN_GIOCATE and s["importo"] and s["profitto"] / s["importo"] < STOP_ROI:
            pausa[k] = today
            send("⏸ STOP %s: %d giocate chiuse, rendimento %.1f%%. Mercato in pausa: revisione con la chat di analisi "
                 "(/riprendi per ripartire)." % (k, s["chiuse"], 100 * s["profitto"] / s["importo"]))
            changed = True
    c = load_json(CASSA, {})
    if not CASSA_URL and c.get("massimo") and c.get("attuale") and "TUTTO" not in pausa \
            and fnum(c["attuale"]) <= (1 + STOP_CASSA) * fnum(c["massimo"]):
        pausa["TUTTO"] = today
        send("⏸ STOP GENERALE: cassa scesa del 25%% dal massimo (%s → %s €). Tutto in pausa." % (c["massimo"], c["attuale"]))
        changed = True
    if changed:
        save_json(STATO, st)
    return changed
