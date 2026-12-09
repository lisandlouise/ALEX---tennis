# ALEX – tennis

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
