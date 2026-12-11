#!/usr/bin/env python3
"""Fase A, prova Betfair Exchange (.it) con la chiave ritardata, da GitHub Actions.

1. login non interattivo con certificato (identitysso-cert.betfair.it)
2. elenco dei mercati tennis disponibili sul .it (prossime 24 ore e in corso): tipi di mercato, competizioni
3. lettura di vincente match e mercati del set (3 livelli back/lay con importi), totale abbinato se c'e'
4. su un mercato in corso: letture ogni 10 secondi per 3 minuti, per vedere ogni quanto cambiano i prezzi
Nessuna scommessa. Non scrive mai credenziali o token nei file.

Secret richiesti: BETFAIR_APP_KEY (chiave ritardata), BETFAIR_USERNAME, BETFAIR_PASSWORD,
BETFAIR_CERT_PFX (file .pfx in base64), BETFAIR_CERT_PASSWORD.
Uscita: data/betfair_prova/AAAAMMGG-HHMM/report.md (+ campione_mercati.json senza dati del conto).
"""
import base64
import collections
import datetime
import json
import os
import pathlib
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import urllib.request

UTC = datetime.timezone.utc
OUT = pathlib.Path("data/betfair_prova") / datetime.datetime.now(UTC).strftime("%Y%m%d-%H%M")
APP = os.environ.get("BETFAIR_APP_KEY", "").strip()
USER = os.environ.get("BETFAIR_USERNAME", "").strip()
PWD = os.environ.get("BETFAIR_PASSWORD", "")
PFX = os.environ.get("BETFAIR_CERT_PFX", "").strip()
PFX_PWD = os.environ.get("BETFAIR_CERT_PASSWORD", "")
LOGIN_URL = "https://identitysso-cert.betfair.it/api/certlogin"
LOGOUT_URL = "https://identitysso.betfair.it/api/logout"
API = "https://api.betfair.com/exchange/betting/json-rpc/v1"
L = []
SECRETS = [s for s in (APP, USER, PWD, PFX_PWD) if s]


def note(x):
    x = str(x)
    for s in SECRETS:
        x = x.replace(s, "***")
    print(x, flush=True)
    L.append(x)


def pem_files():
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "cryptography"], check=True)
    from cryptography.hazmat.primitives.serialization import pkcs12, Encoding, PrivateFormat, NoEncryption
    key, cert, _ = pkcs12.load_key_and_certificates(base64.b64decode(PFX), PFX_PWD.encode() or None)
    d = tempfile.mkdtemp()
    cp, kp = os.path.join(d, "c.crt"), os.path.join(d, "c.key")
    open(cp, "wb").write(cert.public_bytes(Encoding.PEM))
    open(kp, "wb").write(key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()))
    os.chmod(kp, 0o600)
    return cp, kp


def login(cp, kp):
    ctx = ssl.create_default_context()
    ctx.load_cert_chain(cp, kp)
    data = urllib.parse.urlencode({"username": USER, "password": PWD}).encode()
    req = urllib.request.Request(LOGIN_URL, data, {"X-Application": APP, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
        obj = json.loads(r.read().decode())
    return obj.get("loginStatus"), obj.get("sessionToken")


def call(token, method, params):
    body = json.dumps({"jsonrpc": "2.0", "method": "SportsAPING/v1.0/" + method, "params": params, "id": 1}).encode()
    req = urllib.request.Request(API, body, {"X-Application": APP, "X-Authentication": token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        obj = json.loads(r.read().decode())
    if "error" in obj:
        raise RuntimeError(json.dumps(obj["error"])[:400])
    return obj["result"]


def book_txt(rb):
    ex = rb.get("ex") or {}
    back = " ".join("%.2f(%.0f€)" % (p["price"], p["size"]) for p in ex.get("availableToBack", [])[:3])
    lay = " ".join("%.2f(%.0f€)" % (p["price"], p["size"]) for p in ex.get("availableToLay", [])[:3])
    return "back %s | lay %s" % (back or "-", lay or "-")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rep = ["# Prova Betfair Exchange .it – %s" % OUT.name, ""]
    missing = [n for n, v in (("BETFAIR_APP_KEY", APP), ("BETFAIR_USERNAME", USER), ("BETFAIR_PASSWORD", PWD),
                              ("BETFAIR_CERT_PFX", PFX)) if not v]
    if missing:
        rep.append("Mancano i secret: %s" % ", ".join(missing))
        (OUT / "report.md").write_text("\n".join(rep), encoding="utf-8")
        return
    token = None
    try:
        cp, kp = pem_files()
        status, token = login(cp, kp)
        rep.append("- **Login da GitHub Actions (IP USA): %s**" % status)
        if status != "SUCCESS":
            rep.append("Login non riuscito: mi fermo qui (vedi `tennis-risposta-exchange.md`).")
            return
        et = call(token, "listEventTypes", {"filter": {}})
        tennis = [e["eventType"]["id"] for e in et if e["eventType"]["name"].lower() == "tennis"]
        rep.append("- Sport disponibili sul .it: %d; tennis id: %s" % (len(et), tennis))
        if not tennis:
            return
        now = datetime.datetime.now(UTC)
        flt = {"eventTypeIds": tennis, "marketStartTime": {"from": (now - datetime.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                          "to": (now + datetime.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")}}
        cat = call(token, "listMarketCatalogue", {"filter": flt, "maxResults": 1000,
                                                  "marketProjection": ["EVENT", "COMPETITION", "MARKET_START_TIME", "RUNNER_DESCRIPTION", "MARKET_DESCRIPTION"]})
        types = collections.Counter(m.get("description", {}).get("marketType", m["marketName"]) for m in cat)
        comps = collections.Counter((m.get("competition") or {}).get("name", "?") for m in cat)
        rep += ["- Mercati tennis (ultime 6 ore + prossime 24): %d" % len(cat),
                "- Tipi di mercato: %s" % dict(types.most_common(25)),
                "- Competizioni: %s" % dict(comps.most_common(25)), ""]
        sample = [{"marketId": m["marketId"], "nome": m["marketName"], "tipo": m.get("description", {}).get("marketType"),
                   "evento": (m.get("event") or {}).get("name"), "competizione": (m.get("competition") or {}).get("name"),
                   "inizio": m.get("marketStartTime"), "giocatori": [r["runnerName"] for r in m.get("runners", [])]} for m in cat[:300]]
        (OUT / "campione_mercati.json").write_text(json.dumps(sample, ensure_ascii=False, indent=1), encoding="utf-8")
        # prezzi: vincente match e mercati del set
        ids = [m["marketId"] for m in cat]
        books = []
        for i in range(0, min(len(ids), 200), 40):
            books += call(token, "listMarketBook", {"marketIds": ids[i:i + 40],
                                                    "priceProjection": {"priceData": ["EX_BEST_OFFERS"]}})
        bmap = {b["marketId"]: b for b in books}
        live = [b for b in books if b.get("inplay") and b.get("status") == "OPEN"]
        rep += ["- Mercati letti: %d; in corso: %d; con totale abbinato > 0: %d" % (
            len(books), len(live), sum(1 for b in books if b.get("totalMatched"))), "", "## Esempi di prezzi", ""]
        shown = collections.Counter()
        for m in cat:
            b = bmap.get(m["marketId"])
            t = m.get("description", {}).get("marketType")
            if not b or shown[t] >= 3:
                continue
            shown[t] += 1
            rep.append("**%s – %s** (%s, %s, abbinato %s)" % ((m.get("event") or {}).get("name"), m["marketName"], t,
                                                               "in corso" if b.get("inplay") else "prematch", b.get("totalMatched")))
            names = {r["selectionId"]: r["runnerName"] for r in m.get("runners", [])}
            for rb in b.get("runners", [])[:3]:
                rep.append("- %s: %s" % (names.get(rb["selectionId"], rb["selectionId"]), book_txt(rb)))
            rep.append("")
        # cadenza degli aggiornamenti su un mercato in corso
        target = next((b for b in live if b["marketId"] in {m["marketId"] for m in cat if m.get("description", {}).get("marketType") == "MATCH_ODDS"}), None) \
            or (live[0] if live else None)
        rep += ["## Aggiornamenti su un mercato in corso (ogni 10 s per 3 minuti)", ""]
        if target:
            last, changes = None, []
            for k in range(18):
                b = call(token, "listMarketBook", {"marketIds": [target["marketId"]], "priceProjection": {"priceData": ["EX_BEST_OFFERS"]}})[0]
                sig = json.dumps([(r.get("ex") or {}).get("availableToBack", [])[:1] for r in b.get("runners", [])])
                if sig != last:
                    changes.append(datetime.datetime.now(UTC).strftime("%H:%M:%S"))
                    last = sig
                time.sleep(10)
            nm = next(((m.get("event") or {}).get("name"), m["marketName"]) for m in cat if m["marketId"] == target["marketId"])
            rep.append("- %s – %s: miglior quota cambiata %d volte in 18 letture, alle %s" % (nm[0], nm[1], len(changes), ", ".join(changes)))
        else:
            rep.append("- Nessun mercato tennis in corso in questo momento.")
    except Exception:
        note("ERRORE: " + traceback.format_exc()[-1500:])
    finally:
        if token:
            try:
                urllib.request.urlopen(urllib.request.Request(LOGOUT_URL, b"", {"X-Application": APP, "X-Authentication": token,
                                                                                "Accept": "application/json"}), timeout=20)
            except Exception:
                pass
        rep += ["", "## Registro", "", "```"] + L + ["```"]
        (OUT / "report.md").write_text("\n".join(rep), encoding="utf-8")


if __name__ == "__main__":
    main()
