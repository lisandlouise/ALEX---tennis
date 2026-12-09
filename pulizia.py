#!/usr/bin/env python3
"""Pulizia del repository: toglie gli script di prova e i dati grezzi delle verifiche (i risultati sono nei documenti
del progetto), aggiorna il README. Si cancella da solo alla fine. Lanciare con il workflow "Esegui script"."""
import pathlib
import subprocess

DA_TOGLIERE = [
    "verifica_fonti_fase0.py", "storico_diretta.py", "live_prova.py", "live_prova2.py", "live_quote_prova.py",
    "rete_live.py", "data/live_prova", "data/reports/fase0/raw", "data/reports/storico_diretta/raw",
    "data/reports/tornei/raw", "pulizia.py",
]

README = """# ALEX – tennis

Raccolta dati e notifiche per il betting tennis (ATP e WTA). Tutto gira su GitHub Actions.

## Programmi
| File | Cosa fa | Workflow |
|---|---|---|
| `mese.py` | Storico mese per mese: TennisExplorer + diretta.it, collegamento partite e giocatori | `storico.yml` (si rilancia da solo) |
| `prematch.py` | Quote prematch con orario, dall'apertura all'inizio (book italiani + TennisExplorer) | `prematch.yml` (sempre attivo) |
| `live.py` | Punteggio e quote live, notifiche Telegram a fine 1° set e dopo il 1° game del 2° set | `live.yml` (sempre attivo) |
| `tornei.py` | Tabella dei tornei con livello e collegamento a diretta.it | `esegui-script.yml` (a mano) |

## Dati
- `data/reference/tournaments.csv` – tornei 2022–2026
- `data/te/AAAA-MM/`, `data/diretta/AAAA-MM/` – partite, quote, statistiche, punto per punto (per mese)
- `data/links/`, `data/players/players.csv` – collegamento tra le fonti e giocatori
- `data/done/` – mesi completati; `data/reports/` – report di qualità
- `data/prematch/`, `data/live/` – rilevazioni in tempo reale

## Secret
`TELEGRAM_TOKEN_TENNIS`, `TELEGRAM_CHAT_ID_TENNIS`
"""


def main():
    for p in DA_TOGLIERE:
        if pathlib.Path(p).exists():
            r = subprocess.run(["git", "rm", "-r", "-q", p], capture_output=True, text=True)
            print("tolto" if r.returncode == 0 else "errore", p, r.stderr.strip())
    pathlib.Path("README.md").write_text(README, encoding="utf-8")
    subprocess.run(["git", "add", "README.md"])


if __name__ == "__main__":
    main()
