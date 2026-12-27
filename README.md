> 🇮🇹 Italian documentation: [README.it.md](README.it.md)

# po-valley-meteo-mcp

[![CI](https://github.com/tonicofonico/po-valley-meteo-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/tonicofonico/po-valley-meteo-mcp/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![MCP stdio](https://img.shields.io/badge/MCP-stdio-7c3aed)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Deterministic, decision-ready Weather MCP server for the Po Valley / Northern Italy (Lombardy).**

Instead of dumping verbose raw JSON into an LLM context window, `po-valley-meteo-mcp` fuses official Italian observations, European/global multi-model ensembles, and local microclimate physics in Python—returning compact, schema-validated JSON (**`<= 1200` chars / < 300 tokens**) with **zero required API keys**.

> **Beta notice & disclaimer:** All microclimate flags, mobility scores (`0–100`), and astronomy indices are **uncalibrated deterministic heuristics** for informational use only. They do **not** replace official warnings from [Protezione Civile](https://www.protezionecivile.gov.it/) or [allertaLOM](https://www.allertalom.regione.lombardia.it/homepage).

---

## Why This Exists

Most weather MCP servers are thin pass-through wrappers over a single global API. `po-valley-meteo-mcp` is built specifically for **daily mobility and outdoor decisions in Lombardy**:

1. **Hyper-local Italian sources:** ARPA Lombardia Socrata sensors, DPC VMI precipitation radar (pure-Python GeoTIFF decoder, zero GDAL), official DPC criticality bulletins, and NOAA METAR surface observations.
2. **Multi-horizon ensembles:** 3-model high-res LAM (`ICON-2I`, `ICON-D2`, `AROME HD`) for 0–72h and a 4-model global ensemble (`ECMWF IFS`, `ECMWF AIFS`, `ICON Global`, `GFS Global`) for days 4–10.
3. **Hard token budget:** progressive compaction (`<= 1200` chars) with explicit `"truncated": true` when fields are trimmed and `"alerts_dpc_coverage": "partial"` when tomorrow's DPC bulletin is not yet issued.
4. **Zero-LLM commute briefings:** SQLite-backed morning/afternoon delta detection (`briefing_mode=True`) for silent scheduled agents.

---

## MCP Tools

| Tool | Horizon | Summary |
| :--- | :--- | :--- |
| `nowcast_urban` | 0–3h | Live ground observations (`ARPA → METAR → LAM`), 15-min rain slots, DPC VMI radar echoes (≤ 30 min), microclimate flags, and `bike`/`walk`/`car` scores. |
| `commute_planner` | Outbound / Return | Two-leg (or one-way) commute evaluation with auto-date rollover, optional `preferred_mode`, and `briefing_mode` afternoon delta alerts persisted in SQLite. |
| `forecast_multi` | 1–10 days | Days 1–3: blended LAM with 3 daily slots (`morning`/`afternoon`/`evening`, omitted on >5d requests); days 4–10: 4-model global ensemble (`IFS + AIFS + ICON + GFS`) + DPC alerts. |
| `outing_compare` | 1–3 locations | Ranks candidate destinations for `trekking`, `lake`, `city`, `bike_tour`, or `astronomy` (astronomical darkness, layered clouds, AOD, 300 hPa jet, dew risk, lunar elevation). |

### Compact Output Example

Instead of 5,000+ tokens of raw weather JSON, every tool enforces a hard `<= 1200`-char budget. Sample `nowcast_urban("milano_centro")` response (**~310 chars / < 95 tokens**, redacted example):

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

## Quick Start (`uvx`)

Run live upstream diagnostics without cloning:

```bash
uvx --from git+https://github.com/tonicofonico/po-valley-meteo-mcp po-valley-meteo --self-check
```

Launch the MCP `stdio` server (uses built-in public sample aliases if no YAML config is present):

```bash
uvx --from git+https://github.com/tonicofonico/po-valley-meteo-mcp po-valley-meteo
```

Or install locally for development / custom configuration:

```bash
git clone https://github.com/tonicofonico/po-valley-meteo-mcp.git
cd po-valley-meteo-mcp
uv sync
cp config.example.yaml config.local.yaml
uv run po-valley-meteo --self-check
```

---

## MCP Client Configuration

> On GUI apps that do not inherit your shell `PATH`, replace `uvx` with its full path (e.g. `which uvx` / `where uvx`).

### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "po_valley_meteo": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/tonicofonico/po-valley-meteo-mcp", "po-valley-meteo"],
      "env": {
        "PO_VALLEY_CONFIG": "/absolute/path/to/config.local.yaml"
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
        "PO_VALLEY_CONFIG": "/absolute/path/to/config.local.yaml"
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
        "PO_VALLEY_CONFIG": "/absolute/path/to/config.local.yaml"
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

An optional example routing & cronjob skill file is included at [skill/SKILL.md](skill/SKILL.md).

---

## Configuration & Environment Variables

Config resolution order:
1. `PO_VALLEY_CONFIG` env var *(explicit missing path fails with `FileNotFoundError`)*
2. `./config.local.yaml` *(gitignored — keep private aliases and routes here)*
3. `./config.example.yaml`
4. Built-in generic defaults (`milano_centro`, `monza`, `prealpi_lago`, DB in `~/.cache/po-valley-meteo-mcp/po_valley_meteo.db`)

| Variable | Optional | Purpose |
| :--- | :---: | :--- |
| `PO_VALLEY_CONFIG` | Yes | Absolute path to custom YAML config (`config.local.yaml`). |
| `GITHUB_TOKEN` | Yes | Read-only PAT sent **only** to `api.github.com` to raise DPC bulletin rate limit (`60` → `5000` req/h). Falls back anonymously on HTTP `401` and sets `"github_token_expired": true`. |
| `OPEN_METEO_API_URL` | Yes | Override forecast endpoint (commercial/self-hosted Open-Meteo). |
| `OPEN_METEO_AIR_QUALITY_URL` | Yes | Override air quality endpoint. |
| `OPEN_METEO_GEOCODING_URL` | Yes | Override geocoding endpoint. |
| `OPEN_METEO_API_KEY` | Yes | Commercial Open-Meteo API key (`apikey` query param; never logged). |

---

## Architecture & Data Sources

```mermaid
flowchart LR
    S["5 Public Sources\n(ARPA · DPC Radar/Alerts\nOpen-Meteo LAM/Global · CAMS · METAR)"] --> F["Parallel Async Fetch\n+ SQLite WAL Cache"]
    F --> E["Deterministic Engines\n(Blend · 11 Flags · Scoring · Astronomy)"]
    E --> C["Compact JSON Guard\n(<= 1200 chars)"]
    C --> T["4 FastMCP Tools\n(stdio)"]
```

- **Nowcasting (0–3h):** ARPA Lombardia Socrata (`647i-nhxk` weather up to 4h old, `nicp-bhqi` split daily PM ≤ 54h + hourly NO2/O3 ≤ 36h, Haversine 15 km) → **fresh NOAA METAR fallback** (within 20 km, ≤ 60 min when ARPA is missing or **≤ 45 min when ARPA > 90 min**; otherwise valid ARPA up to 4h is kept) → Open-Meteo LAM; DPC VMI Radar (3-step REST + pure-Python Float32 GeoTIFF decoder, `<= 30 min` freshness); CAMS AQ/AOD with automatic `cams_europe == 0.0 → cams_global` fallback.
- **Short-range (0–72h):** single-request LAM blend — `italia_meteo_arpae_icon_2i` (`0.45`), `icon_d2` (`0.35`), `meteofrance_arome_france_hd` (`0.20`).
- **Medium/long-range (4–10d):** single-request 4-model global ensemble — `ecmwf_ifs025` (`0.35`), `ecmwf_aifs025_single` (`0.25`), `icon_global` (`0.25`, cutoff ~day 8), `gfs_global` (`0.15`), with per-field weight renormalization (e.g. AIFS has no gusts) and spread-based `confidence`/`divergence_note`.
- **DPC Alerts:** `pcm-dpc` criticality bulletins (60-min manifest cache, 30-day zone cache, explicit `alerts_dpc_coverage: "partial"` when today is green/known and tomorrow is not yet issued).
- **Deterministic Engines:** 11 Po Valley flags (`fog_risk`, `black_ice`, `frost_risk`, `snow_risk`, `heat_stress`, `hail_risk`, `severe_storm`, `foehn`, `pm25_high`, `pm10_high`, `dpc_alert`), mobility/outdoor scoring (`0–100`), astronomical darkness sky quality (`astral`).
- **Resilience:** shared FastMCP lifespan (`AsyncCache` SQLite WAL with `busy_timeout=5000` + `httpx.AsyncClient` with `User-Agent`), resilient hot-reload keeping the last valid config on YAML errors, periodic cache purge, and bounded stale fallback.

---

## Known Limitations

- **Heuristic thresholds & weights:** model weights and the 11 microclimate rules are domain heuristics, not statistically calibrated against multi-year archives.
- **Model family correlation:** `ICON-2I` + `ICON-D2` share `0.80` of short-range weight; `ECMWF IFS` + `AIFS` share initial analysis (`0.60` of global weight), so spread-based `confidence` measures inter-model agreement rather than calibrated probability.
- **AIFS temporal resolution:** Open-Meteo serves `ecmwf_aifs025_single` interpolated from 6-hour native steps and without surface gusts.
- **Astronomy seeing proxy:** 300 hPa jet wind and 850–500 hPa shear do not capture urban boundary-layer turbulence.
- **ARPA Socrata lag:** Regione Lombardia `647i-nhxk` declares a **6-hour** official update cadence; timestamps are fixed UTC+1 (CET) year-round and handled accordingly. Production `nowcast_urban` keeps a 4-hour (`240 min`) freshness cap, while `--self-check --strict` warns (`stale_upstream`) between 4h and 8h (`480 min`) and fails beyond 8h.

---

## Data Licenses, Privacy & Attribution

Source code is licensed under **[MIT](LICENSE)**. Upstream data sources keep their own licenses—see **[NOTICE](NOTICE)** for full details:

- **Open-Meteo:** CC BY 4.0 data; **free API is restricted to non-commercial use** ([Terms](https://open-meteo.com/en/terms)). Commercial users must set `OPEN_METEO_*` env vars to a licensed/self-hosted endpoint.
- **ARPA Lombardia / Regione Lombardia:** Open Data Portal (`647i-nhxk`, `nf78-nj6b`, `nicp-bhqi`, `ib47-atvt`).
- **DPC Criticality Bulletins:** CC BY 4.0 (`pcm-dpc`).
- **DPC Radar VMI:** **CC BY-SA 4.0** (separate from MIT source code).
- **NOAA / NWS AWC (METAR):** US public domain.

See **[SECURITY.md](SECURITY.md)** for outbound coordinate data flows and local cache privacy details.

---

## Development & Testing

```bash
uv run ruff check .
uv run mypy src tests
uv run pytest
uv run po-valley-meteo --self-check
uv run po-valley-meteo --self-check --strict
uv run pytest -m live
```

See [CHANGELOG.md](CHANGELOG.md) for release notes.
