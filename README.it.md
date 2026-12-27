> 🇬🇧 English documentation: [README.md](README.md)

# po-valley-meteo-mcp

[![CI](https://github.com/tonicofonico/po-valley-meteo-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/tonicofonico/po-valley-meteo-mcp/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![MCP stdio](https://img.shields.io/badge/MCP-stdio-7c3aed)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Server MCP meteo deterministico e decision-ready per la Po Valley / Northern Italy (Lombardy).**

Invece di scaricare JSON grezzi e verbosi nel contesto dell'LLM, `po-valley-meteo-mcp` fonde osservazioni ufficiali italiane, ensemble europei/globali e fisica del microclima lombardo in Python, restituendo JSON compatti e validati (**`<= 1200` caratteri / < 300 token**) con **zero API key obbligatorie**.

> **Nota beta & disclaimer:** Tutti i flag microclimatici, i punteggi di mobilità (`0–100`) e gli indici astronomici sono **euristiche deterministiche non calibrate statisticamente**, a solo scopo informativo. **Non sostituiscono** le allerte ufficiali della [Protezione Civile](https://www.protezionecivile.gov.it/) o di [allertaLOM](https://www.allertalom.regione.lombardia.it/homepage).

---

## Tool MCP Esposti

| Tool | Orizzonte | Descrizione |
| :--- | :--- | :--- |
| `nowcast_urban` | 0–3h | Stato reale al suolo (`ARPA → METAR → LAM`), slot pioggia 15-min, radar VMI DPC (≤ 30 min), flag microclimatici e score `bike`/`walk`/`car`. |
| `commute_planner` | Andata / Ritorno | Valutazione tratta (o sola andata), `date` automatica, `preferred_mode` opzionale e `briefing_mode` con delta pomeridiano su SQLite. |
| `forecast_multi` | 1–10 giorni | Giorni 1–3: blending LAM a 3 fasce (`morning`/`afternoon`/`evening`, omesse se `> 5g`); giorni 4–10: ensemble globale 4 modelli (`IFS + AIFS + ICON + GFS`) + allerte DPC. |
| `outing_compare` | 1–3 mete | Classifica per profili `trekking`, `lake`, `city`, `bike_tour` e `astronomy` (buio astronomico, nuvolosità stratificata, AOD, jet 300 hPa, `dew_risk`, luna). |

### Esempio di output compatto

Invece di oltre 5.000 token di JSON meteo grezzo, ogni tool rispetta il budget hard `<= 1200` caratteri. Esempio di risposta `nowcast_urban("milano_centro")` (**~310 caratteri / < 95 token**, esempio illustrativo):

```json
{
  "location": "milano_centro",
  "status": "ok",
  "temp_c": 1.6,
  "rh_pct": 96,
  "wind_kmh": 3.5,
  "pm25": 26.0,
  "src": "arpa",
  "flags": ["fog_risk"],
  "scores": {
    "bike": {"score": 74, "penalties": ["fog_risk -15", "cold -11"]},
    "walk": {"score": 82, "penalties": ["fog_risk -8", "cold -10"]},
    "car": {"score": 78, "penalties": ["fog_risk -22"]}
  },
  "alerts_dpc": "green"
}
```

---

## Avvio rapido (`uvx`)

Diagnostica live senza clonare il repository:

```bash
uvx --from git+https://github.com/tonicofonico/po-valley-meteo-mcp po-valley-meteo --self-check
```

Avvio del server MCP `stdio` (senza file YAML usa alias di esempio integrati):

```bash
uvx --from git+https://github.com/tonicofonico/po-valley-meteo-mcp po-valley-meteo
```

Installazione locale per sviluppo o configurazione personalizzata:

```bash
git clone https://github.com/tonicofonico/po-valley-meteo-mcp.git
cd po-valley-meteo-mcp
uv sync
cp config.example.yaml config.local.yaml
uv run po-valley-meteo --self-check
```

---

## Configurazione nei Client MCP

> Nelle app grafiche che non ereditano il `PATH` della shell, sostituisci `uvx` con il percorso assoluto (`which uvx` / `where uvx`).

### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "po_valley_meteo": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/tonicofonico/po-valley-meteo-mcp", "po-valley-meteo"],
      "env": {
        "PO_VALLEY_CONFIG": "/percorso/assoluto/config.local.yaml"
      }
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)
```json
{
  "mcpServers": {
    "po_valley_meteo": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/tonicofonico/po-valley-meteo-mcp", "po-valley-meteo"],
      "env": {
        "PO_VALLEY_CONFIG": "/percorso/assoluto/config.local.yaml"
      }
    }
  }
}
```

### VS Code (`.vscode/mcp.json`)
```json
{
  "servers": {
    "po_valley_meteo": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/tonicofonico/po-valley-meteo-mcp", "po-valley-meteo"],
      "env": {
        "PO_VALLEY_CONFIG": "/percorso/assoluto/config.local.yaml"
      }
    }
  }
}
```

### Hermes Agent (`~/.hermes/config.yaml`)
```yaml
mcp_servers:
  po_valley_meteo:
    command: "uv"
    args: ["--directory", "/path/to/po-valley-meteo-mcp", "run", "po-valley-meteo"]
    env:
      PO_VALLEY_CONFIG: "/path/to/po-valley-meteo-mcp/config.local.yaml"
    connect_timeout: 30
```

Un esempio opzionale di skill/routing e cronjob è disponibile in [skill/SKILL.md](skill/SKILL.md).

---

## Configurazione e Variabili d'Ambiente

Ordine di risoluzione:
1. `PO_VALLEY_CONFIG` *(se impostato a un percorso inesistente genera `FileNotFoundError`)*
2. `./config.local.yaml` *(escluso da Git in `.gitignore`)*
3. `./config.example.yaml`
4. Configurazione default integrata (`milano_centro`, `monza`, `prealpi_lago`, DB in `~/.cache/po-valley-meteo-mcp/po_valley_meteo.db`)

| Variabile | Opzionale | Scopo |
| :--- | :---: | :--- |
| `PO_VALLEY_CONFIG` | Sì | Percorso assoluto del file YAML personalizzato (`config.local.yaml`). |
| `GITHUB_TOKEN` | Sì | PAT read-only inviato **solo** a `api.github.com` per alzare il rate limit DPC (`60` → `5000` req/h). Fallback anonimo su `HTTP 401` e flag `"github_token_expired": true`. |
| `OPEN_METEO_API_URL` | Sì | Override endpoint previsioni (Open-Meteo commerciale o self-hosted). |
| `OPEN_METEO_AIR_QUALITY_URL` | Sì | Override endpoint qualità aria. |
| `OPEN_METEO_GEOCODING_URL` | Sì | Override endpoint geocoding. |
| `OPEN_METEO_API_KEY` | Sì | API key Open-Meteo commerciale (parametro `apikey`, mai loggata). |

---

## Architettura e Sorgenti Dati

```mermaid
flowchart LR
    S["5 Sorgenti Pubbliche\n(ARPA · DPC Radar/Allerte\nOpen-Meteo LAM/Global · CAMS · METAR)"] --> F["Fetch Async Parallelo\n+ Cache SQLite WAL"]
    F --> E["Motori Deterministici\n(Blend · 11 Flag · Scoring · Astronomia)"]
    E --> C["Guardia JSON Compatto\n(<= 1200 char)"]
    C --> T["4 Tool FastMCP\n(stdio)"]
```

- **Nowcasting (0–3h):** ARPA Lombardia Socrata (`647i-nhxk` meteo fino a 4h, `nicp-bhqi` query split PM giornalieri ≤ 54h + gas orari ≤ 36h, Haversine 15 km) → **fallback METAR live NOAA** (entro 20 km, ≤ 60 min se ARPA assente oppure **≤ 45 min se ARPA > 90 min**; altrimenti un dato ARPA valido fino a 4h resta in uso) → Open-Meteo LAM; Radar VMI DPC (protocollo 3-step + decoder GeoTIFF pure-Python Float32, freschezza **≤ 30 min**); CAMS AQ/AOD con guardia `cams_europe == 0.0 → cams_global`.
- **Breve termine (0–72h):** blending LAM in chiamata singola — `italia_meteo_arpae_icon_2i` (`0.45`), `icon_d2` (`0.35`), `meteofrance_arome_france_hd` (`0.20`).
- **Medio-lungo termine (4–10g):** ensemble globale a 4 modelli in singola chiamata HTTP — `ecmwf_ifs025` (`0.35`), `ecmwf_aifs025_single` (`0.25`), `icon_global` (`0.25`, cutoff ~giorno 8), `gfs_global` (`0.15`), con rinormalizzazione per campo (es. raffiche assenti su AIFS) e `confidence`/`divergence_note` basati sullo spread.
- **Allerte DPC:** bollettini ufficiali `pcm-dpc` (cache manifest 60 min, cache zona 30 gg, campo `alerts_dpc_coverage: "partial"` se oggi è noto/verde e domani non è ancora emesso).
- **Trasparenza compattazione:** se il budget guard `<= 1200` char rimuove campi o giorni, aggiunge `"truncated": true`.
- **Motori deterministici:** 11 flag microclimatici (`fog_risk`, `black_ice`, `frost_risk`, `snow_risk`, `heat_stress`, `hail_risk`, `severe_storm`, `foehn`, `pm25_high`, `pm10_high`, `dpc_alert`), scoring `0–100`, astronomia su buio astronomico (`astral`).
- **Resilienza:** lifespan FastMCP condiviso (`AsyncCache` SQLite WAL con `busy_timeout=5000` + `httpx.AsyncClient` con `User-Agent`), hot-reload resiliente che mantiene l'ultima config valida in caso di errori YAML, purge periodico.

---

## Limiti Noti

- **Soglie e pesi euristici:** non calibrati statisticamente su serie storiche multi-anno.
- **Correlazione famiglie di modelli:** `ICON-2I` + `ICON-D2` condividono l'`80%` del breve termine; `ECMWF IFS` + `AIFS` condividono l'analisi iniziale (`60%` del globale).
- **Risoluzione temporale AIFS:** step nativi a 6h interpolati da Open-Meteo e privi di raffiche al suolo.
- **Seeing astronomico:** il vento a 300 hPa e lo shear 850–500 hPa non catturano la turbolenza dello strato limite urbano.
- **Latenza ARPA Socrata:** il dataset `647i-nhxk` dichiara una cadenza ufficiale di aggiornamento di **6 ore**; timestamp pubblicati in `UTC+1` fisso tutto l'anno (gestito correttamente nel codice). In produzione `nowcast_urban` mantiene il limite operativo di 4h (`240 min`), mentre `--self-check --strict` segnala avviso (`stale_upstream`) tra 4h e 8h (`480 min`) e fallisce oltre 8h.

---

## Licenze, Privacy e Attribuzioni

Il codice sorgente è rilasciato sotto licenza **[MIT](LICENSE)**. I dati upstream mantengono le rispettive licenze — vedi **[NOTICE](NOTICE)**:

- **Open-Meteo:** dati CC BY 4.0; **endpoint gratuito solo per uso non commerciale** ([Termini](https://open-meteo.com/en/terms)).
- **ARPA Lombardia / Regione Lombardia:** Portale Open Data (`647i-nhxk`, `nf78-nj6b`, `nicp-bhqi`, `ib47-atvt`).
- **DPC Bollettini Criticità:** CC BY 4.0 (`pcm-dpc`).
- **Radar-DPC VMI:** **CC BY-SA 4.0** (separato dal codice MIT).
- **NOAA / NWS AWC (METAR):** pubblico dominio US.

Vedi **[SECURITY.md](SECURITY.md)** per i flussi di coordinate verso API esterne e la gestione della cache locale.

---

## Sviluppo e Test

```bash
uv run ruff check .
uv run mypy src tests
uv run pytest
uv run po-valley-meteo --self-check
uv run po-valley-meteo --self-check --strict
uv run pytest -m live
```

Note di rilascio in [CHANGELOG.md](CHANGELOG.md).
