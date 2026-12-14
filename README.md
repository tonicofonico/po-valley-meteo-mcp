# padana-meteo-mcp

Server **MCP (Model Context Protocol)** Python leggero, asincrono e 100% deterministico, ottimizzato per il microclima della **Pianura Padana (Lombardia)**. Progettato per collegarsi a **Hermes Agent** (o qualsiasi client MCP `stdio`) con risposte JSON ultra-compatte (< 300 token per chiamata) e **zero API key**.

## Tool MCP Esposti

| Tool | Orizzonte | Descrizione |
| :--- | :--- | :--- |
| `nowcast_urban` | 0–3h | Stato reale al suolo, slot 15-min di pioggia, flag padani e score `bike`/`walk`/`car`. |
| `commute_planner` | Andata / Ritorno | Valutazione tratta (o sola andata), `date` automatica e `briefing_mode` con delta pomeridiano SQLite. |
| `forecast_padana` | 1–10 giorni | Giorni 1–3 blending LAM a 3 fasce (`morning`/`afternoon`/`evening`); giorni 4–10 ECMWF + allerte DPC. |
| `outing_compare` | 1–3 mete | Valutazione e classifica per profili `trekking`, `lake`, `city`, `bike_tour` e `astronomy`. |

## Architettura

- **3 orizzonti temporali:**
  1. **Nowcasting (0–3h):** sensori live ARPA Lombardia, eco radar VMI Protezione Civile e slot 15-minuti LAM.
  2. **Breve durata multi-modello (3–72h):** blending pesato `ICON-2I (0.45) + ICON-D2 (0.35) + AROME (0.20)` con calcolo deterministico di `confidence` e `divergence_note`.
  3. **Medio-lungo termine & gite (3–10 giorni):** ECMWF IFS + allerte ufficiali `pcm-dpc` + modulo astronomia su buio astronomico (`astral`).
- **Motori deterministici locali (`src/padana_meteo/engine/`):**
  - Rilevatori microclima padano: `fog_risk`, `black_ice`, `frost_risk`, `snow_risk`, `heat_stress`, `hail_risk`, `severe_storm`, `foehn`, `pm25_high`, `pm10_high`, `dpc_alert`.
  - Scoring `0–100` per `bike`, `walk`, `car`, `weekend_outdoor` (`trekking`, `lake`, `city`, `bike_tour`) e `astronomy`.
- **Degradazione controllata:** fetch paralleli con `asyncio.gather`, timeout 6s per sorgente e cache SQLite (`aiosqlite` in WAL mode) con fallback automatico e cache stale per allerte DPC.

## Sorgenti Dati (gratuite, senza API key)

- **ARPA Lombardia (Socrata Open Data):** anagrafiche attive (`datastop IS NULL`) e osservazioni validate (`stato` in `'VA'`/`'VV'`) per meteo (`nf78-nj6b`, `647i-nhxk`, freschezza ≤ 4h) e qualità aria (`ib47-atvt`, `nicp-bhqi`, query separate per medie giornaliere PM10/PM2.5 ≤ 54h e gas orari NO2/O3). Seleziona le stazioni con Haversine entro 15 km; per la qualità dell'aria aggrega i singoli inquinanti (`pm25`, `pm10`, `no2`, `o3`) dalle stazioni valide più vicine e integra solo `pm25`/`aod` da CAMS in caso di assenza di PM2.5 ARPA (fallback completo su Open-Meteo/CAMS se nessuna stazione è utile, con retry automatico su `cams_global` se `cams_europe` restituisce tutti `0.0`).
- **Open-Meteo & CAMS:** LAM (`italia_meteo_arpae_icon_2i`, `icon_d2`, `meteofrance_arome_france_hd`), ECMWF (`ecmwf_ifs025`), livelli barici (`300/500/850 hPa`), CAMS AQ/AOD e geocoding Lombardia.
- **AviationWeather METAR (NOAA):** bollettini aeroportuali live per gli scali padani (`LIML`, `LIMC`, `LIME`, `LIPO`, `LIPX`, `LIMS`, `LIMN` entro 20 km, cache 15 min) per rilevare visibilità ridotta, nebbia (`FG`/`BCFG`/`BR`), fenomeni congelanti (`FZFG`/`FZRA`/`FZDZ`) e fungere da fallback live su temperatura, punto di rugiada e vento (`src: "metar"`, ≤ 60 min) quando la telemetria ARPA è in ritardo.
- **Protezione Civile (DPC):**
  - **Radar VMI:** usa il protocollo REST a 3 step su `radar-api.protezionecivile.it` (`GET /findLastProductByType?type=VMI` → `POST /downloadProduct` con header `Origin` → `GET` streaming limitato sull'URL pre-signed S3 per il GeoTIFF) e decodifica i raster Float32 (raw/TIFF LZW/zlib, proiezione Transverse Mercator sferica DPC) con un **decoder GeoTIFF pure-Python nativo** (zero dipendenze GDAL). Se il frame è scaduto (> 90 min), corrotto o irraggiungibile degrada a `"radar": "unavailable"`; se fuori copertura raster restituisce `"radar": "no_coverage"` (in entrambi i casi il radar non conferma cielo pulito). Se `radar` è omesso, non risultano echi sopra soglia entro 25 km.
  - **Allerte criticità:** risoluzione dinamica dell'ultimo bollettino dal repository GitHub `pcm-dpc/DPC-Bollettini-Criticita-Idrogeologica-Idraulica` (manifest `today.topo_json` → TopoJSON/GeoJSON con supporto alias `IM-XX` / `Lomb-XX`).

## Installazione (`uv`)

```bash
git clone https://github.com/tonicofonico/padana-meteo-mcp.git
cd padana-meteo-mcp
uv sync
```

Verifica installazione, CLI e sorgenti reali:

```bash
uv run padana-meteo --help
uv run padana-meteo --self-check
```

## Configurazione Locale

Copia il template pubblico in `config.local.yaml` (già escluso da Git in `.gitignore`) e personalizza alias, tratte e soglie:

```bash
cp config.example.yaml config.local.yaml
```

Ordine di risoluzione del file di configurazione:
1. Variabile d'ambiente `PADANA_CONFIG`
2. `./config.local.yaml`
3. Fallback su `./config.example.yaml`

I path relativi in `cache.db_path` vengono risolti automaticamente rispetto alla directory del file YAML caricato.

Opzionale: impostare la variabile d'ambiente `GITHUB_TOKEN` (PAT read-only pubblico) per aumentare il rate limit delle API GitHub usate per i bollettini DPC (`60` → `5000` req/ora). Se il token è scaduto o rifiutato (`HTTP 401`), il server degrada automaticamente in modalità anonima e segnala `"github_token_expired": true`.

## Integrazione Hermes Agent

Aggiungi il server in `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  padana_meteo:
    command: "uv"
    args: ["--directory", "/path/to/padana-meteo-mcp", "run", "padana-meteo"]
    env:
      PADANA_CONFIG: "/path/to/padana-meteo-mcp/config.local.yaml"
    tools:
      include: [nowcast_urban, commute_planner, forecast_padana, outing_compare]
```

Copia o collega [skill/SKILL.md](skill/SKILL.md) in `~/.hermes/skills/padana-meteo/SKILL.md` per abilitare il routing automatico dei 4 tool e la risposta silenziosa `[SILENT]` nei cronjob, poi verifica il collegamento MCP con Hermes:

```bash
hermes mcp test padana_meteo
```

### Esempi Cronjob Hermes

- **Briefing mattutino (`10 7 * * 1-5`, `timezone: Europe/Rome`):**
  > Esegui il protocollo briefing mattutino della skill `padana-meteo` chiamando `commute_planner(route="commute_esempio", briefing_mode=True)`. In caso di errore MCP o `status="unavailable"` segnala il disservizio in 1–2 righe; se `status="ok"` e `notify` è esplicitamente `false` rispondi esattamente `[SILENT]`; altrimenti scrivi max 3 righe con motivo e mezzo consigliato.
- **Check ritorno pomeridiano (`30 16 * * 1-5`, `timezone: Europe/Rome`):**
  > Esegui il controllo pomeridiano della skill `padana-meteo` chiamando `commute_planner(route="commute_esempio", briefing_mode=True)`. In caso di errore MCP o `status="unavailable"` segnala il disservizio in 1–2 righe; se `status="ok"` e `notify` è esplicitamente `false` rispondi esattamente `[SILENT]`; altrimenti segnala in max 3 righe il peggioramento rispetto al mattino e il mezzo consigliato.

## Sviluppo e Test

Tutti i test sono completamente offline (mock HTTP con `respx` + fixture JSON in `tests/fixtures/`):

```bash
uv run pytest
uv run ruff check .
uv run padana-meteo --help
```

Per eseguire i test di integrazione live contro le API reali e la diagnostica rapida:

```bash
uv run padana-meteo --self-check
uv run pytest -m live
```
