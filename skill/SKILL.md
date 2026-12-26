---
name: po-valley-meteo
description: Guida operativa per consultare il server MCP po-valley-meteo (nowcasting, tragitti casa-lavoro, previsioni Lombardia e gite/astronomia) e gestire i briefing cronjob di Hermes.
---

# Po Valley Meteo — Routing & Protocollo Operativo

Usa esclusivamente i 4 tool MCP di `po_valley_meteo` per rispondere alle richieste meteo in Po Valley (Lombardy).

## 1. Routing dei 4 Tool

- **Una sola chiamata tool per richiesta:** esegui esattamente una chiamata al tool più adatto senza mai affiancare o sostituire tool meteo generici o ricerche web per la Lombardia.
- **`outing_compare` supporta 1–3 località:** può essere chiamato anche con una singola località (es. `["Lecco"]` — usa nomi reali di comuni lombardi, coordinate `"lat,lon"` o alias effettivamente configurati — per valutare una serata `astronomy` o un'uscita singola).

| Intento Utente | Tool MCP | Parametri chiave |
| :--- | :--- | :--- |
| Uscita immediata / "piove adesso?" / "come mi muovo ora?" | `nowcast_urban` | `location` (alias config, comune lombardo o `"lat,lon"`) |
| Tragitto casa-lavoro andata/ritorno / scelta bici vs mezzi/auto | `commute_planner` | `route` (alias config, con `preferred_mode` opzionale `car`/`bike`/`walk`) oppure `origin`, `destination`, `depart_at`, `return_at` |
| Previsioni multi-giorno (1–10 giorni) su una località | `forecast_multi` | `location`, `horizon_days` (default `3`, range `1–10`) |
| Valutazione/confronto gite weekend (1–3 mete) o serata telescopio | `outing_compare` | `locations` (1–3 mete), `date_start`, `date_end` (`YYYY-MM-DD`), `profile` (`trekking`, `lake`, `city`, `bike_tour`, `astronomy`) |

## 2. Regole di Sintesi per l'Utente

- **Risposta diretta e decisionale:** apri subito con la scelta consigliata (mezzo migliore, fascia oraria ottimale o meta vincente) e i dati essenziali (temperatura, pioggia, PM2.5/flag rilevanti).
- **Data esplicita su `commute_planner`:** se `commute_planner` restituisce un campo `date` diverso dalla data odierna (es. chiamata serale valutata automaticamente per domani), esplicita sempre chiaramente il giorno di riferimento nella risposta.
- **Radar opzionale / silenzioso:** il campo `radar` compare nell'output di `nowcast_urban` **solo** se sono presenti echi sopra soglia entro 25 km (`active=true`) oppure in caso di stato anomalo (`"unavailable"` / `"no_coverage"`). Se il campo `radar` è assente significa che non ci sono echi radar sopra soglia entro 25 km; se invece è `"radar": "no_coverage"` o `"radar": "unavailable"`, il radar non può confermare cielo pulito — affidati a `rain_windows` e osservazioni al suolo senza trattarlo come conferma di cielo sereno.
- **Zero gergo interno o dump JSON:** non incollare mai payload grezzi o chiavi tecniche dei tool.
- **Gestione `confidence`:** cita l'affidabilità o la divergenza tra modelli **solo** se `confidence < 0.70` o se è presente `divergence_note`.
- **Allerte e flag microclimatici:** evidenzia sempre eventuali flag critici (`black_ice`, `frost_risk`, `snow_risk`, `fog_risk`, `hail_risk`, `pm25_high`, `dpc_alert`) e spiegane l'impatto pratico sulla scelta del mezzo.
- **Profilo `astronomy`:** indica sempre `best_window`, nuvolosità effettiva (`cloud_eff_pct`), eventuale `dew_risk` (fasce anticondensa), trasparenza (`aod`) / seeing (`jet300_ms`) e presenza lunare (`moon_pct`).
- **Token GitHub scaduto:** se un tool restituisce `"github_token_expired": true`, aggiungi sempre a fine risposta un promemoria breve di 1 riga per ricordare all'utente di aggiornare o rinnovare `GITHUB_TOKEN` (senza violare `[SILENT]` nei cronjob quando `status` è `"ok"` e `notify` è `false`).

## 3. Protocollo Cronjob (Mattina `07:10` e Pomeriggio `16:30`, `timezone: Europe/Rome`)

Quando sei invocato da un cronjob di briefing automatico:

1. Chiama `commute_planner` con `route="<nome_tratta>"` e `briefing_mode=True`.
2. Valuta lo stato e il campo `notify` nella risposta:
   - Se si verifica un errore MCP o `status` è `"unavailable"` o `notify_reasons` contiene `"data_unavailable"`: **non rispondere mai `[SILENT]`**; segnala l'indisponibilità dei dati in 1–2 righe sintetiche.
   - Se `status` è `"ok"` e `notify` è esplicitamente `false`: **non invocare alcun tool di invio messaggi** e rispondi **esattamente** con la stringa `[SILENT]` (nessun altro testo).
   - Se `notify` è `true`: scrivi al massimo **3 righe** sintetiche con:
     1. Motivo dell'allerta (`notify_reasons` / finestra oraria critica).
     2. Impatto concreto su andata e/o ritorno (pioggia, ghiaccio, PM2.5, calo score).
     3. Mezzo consigliato (`recommended_mode`).
