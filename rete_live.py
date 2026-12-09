#!/usr/bin/env python3
"""Terza prova live: apre la pagina di una partita in corso su diretta.it con un browser vero (Chromium senza
finestra, su GitHub Actions) e registra TUTTE le richieste che la pagina fa per 90 secondi, comprese le
connessioni websocket. Cosi' si vede esattamente da dove arrivano le quote live.

Uscita: data/live_prova/AAAAMMGG-HHMM-c/ (report.md, richieste.json, risposte_*.txt, websocket.txt).
Installa da solo il browser (pip install playwright). Richiede mese.py.
"""
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import mese

UTC = datetime.timezone.utc
OUT = pathlib.Path("data/live_prova") / (datetime.datetime.now(UTC).strftime("%Y%m%d-%H%M") + "-c")
ATTESA = int(os.environ.get("ATTESA", "90"))


def install():
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
    subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"], check=True)


def pick_match():
    st, html = mese.http_get(mese.DI + "/tennis/")
    m = re.search(r"feed_sign[\"']?\s*[:=]\s*[\"']([A-Za-z0-9]{4,20})", html or "")
    if m:
        mese.SIGN["v"] = m.group(1)
    st, txt = mese.http_get("%s/x/feed/f_2_0_1_it_1" % mese.DI, mese.feed_headers())
    recs = [r for r in mese.parse_feed(txt) if r.get("AB") == "2" and "SINGOLARE" in (r.get("_stage") or "").upper()]
    recs.sort(key=lambda r: (0 if (r.get("_stage") or "").startswith(("ATP", "WTA")) else
                             1 if (r.get("_stage") or "").startswith("CHALLENGER") else 2))
    return recs


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    recs = pick_match()
    if not recs:
        (OUT / "report.md").write_text("Nessuna partita in corso: rilanciare quando ci sono partite.\n", encoding="utf-8")
        return
    install()
    from playwright.sync_api import sync_playwright
    eid = recs[0]["AA"]
    title = "%s – %s (%s)" % (recs[0].get("AE"), recs[0].get("AF"), recs[0].get("_stage"))
    reqs, ws_log, bodies = [], [], {}
    t0 = time.time()
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(locale="it-IT", user_agent=mese.UA, viewport={"width": 1280, "height": 2000})
        page = ctx.new_page()

        def on_request(rq):
            reqs.append({"t": round(time.time() - t0, 1), "metodo": rq.method, "url": rq.url,
                         "tipo": rq.resource_type, "post": (rq.post_data or "")[:2000]})

        def on_response(rs):
            u = rs.url
            if any(k in u for k in ("lsapp", "/x/feed/", "graphql", "odds", "fsds")):
                try:
                    b = rs.text()
                except Exception:
                    b = ""
                key = re.sub(r"[^A-Za-z0-9]+", "_", u.split("?", 1)[0][-40:] + "_" + u.split("?", 1)[-1][:60])
                bodies.setdefault(key, []).append({"t": round(time.time() - t0, 1), "url": u, "status": rs.status,
                                                   "corpo": b[:20000]})

        def on_ws(ws):
            ws_log.append("APERTO %.1f %s" % (time.time() - t0, ws.url))
            ws.on("framereceived", lambda payload: ws_log.append("RICEVUTO %.1f %s" % (time.time() - t0, str(payload)[:1500])))
            ws.on("framesent", lambda payload: ws_log.append("INVIATO %.1f %s" % (time.time() - t0, str(payload)[:1500])))

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("websocket", on_ws)
        url = "%s/partita/%s/#/riassunto-partita/riassunto-partita" % (mese.DI, eid)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        for label in ("Accetto", "Accetta", "Accept", "ACCETTO"):
            try:
                page.get_by_role("button", name=re.compile(label, re.I)).first.click(timeout=3000)
                break
            except Exception:
                pass
        page.wait_for_timeout(ATTESA * 500)
        try:
            page.get_by_text(re.compile("QUOTE LIVE", re.I)).first.click(timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(ATTESA * 500)
        page.screenshot(path=str(OUT / "pagina.png"), full_page=True)
        (OUT / "testo_pagina.txt").write_text(page.inner_text("body")[:30000], encoding="utf-8")
        br.close()
    (OUT / "richieste.json").write_text(json.dumps(reqs, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / "websocket.txt").write_text("\n".join(ws_log[:3000]), encoding="utf-8")
    (OUT / "risposte.json").write_text(json.dumps(bodies, ensure_ascii=False, indent=1)[:3000000], encoding="utf-8")
    interesting = [r for r in reqs if any(k in r["url"] for k in ("lsapp", "/x/feed/", "graphql", "odds", "fsds"))]
    L = ["# Prova live 3 – richieste della pagina", "", "Partita: %s (%s)" % (title, eid), "",
         "- Richieste totali: %d; verso dati (lsapp, feed, graphql, odds): %d; websocket: %d righe" % (
             len(reqs), len(interesting), len(ws_log)), "", "## Richieste verso i dati", ""]
    seen = set()
    for r in interesting:
        k = r["url"].split("&_=")[0]
        if k in seen:
            continue
        seen.add(k)
        L.append("- %.1fs %s %s %s" % (r["t"], r["metodo"], r["url"][:300], ("POST " + r["post"][:300]) if r["post"] else ""))
    L += ["", "## Websocket (prime righe)", "", "```"] + [x[:400] for x in ws_log[:40]] + ["```"]
    (OUT / "report.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()
