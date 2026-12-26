# Security & Privacy Policy

## Outbound Data Flows

`po-valley-meteo-mcp` runs locally over MCP `stdio` and sends **no telemetry**. However, resolving weather conditions requires sending **geographic coordinates** (latitude/longitude) over HTTPS to external upstream APIs:

| Destination | Data Sent | Purpose |
| :--- | :--- | :--- |
| Open-Meteo (`api.open-meteo.com`, `air-quality-api.open-meteo.com`, `geocoding-api.open-meteo.com`) or custom `OPEN_METEO_*` URLs | Coordinates (rounded to 4 decimals), forecast parameters, optional `OPEN_METEO_API_KEY`; municipality name for geocoding | LAM/global forecasts, upper-air winds, CAMS air quality/AOD, geocoding |
| ARPA Lombardia (`www.dati.lombardia.it`) | Station bounding/distance queries derived from coordinates | Ground weather and air quality observations |
| NOAA Aviation Weather (`aviationweather.gov`) | Nearest ICAO airport code (e.g., `LIML`, `LIMC`) | Live METAR surface telemetry & fog/freezing phenomena |
| Protezione Civile Radar (`radar-api.protezionecivile.it` + pre-signed S3 URL) | Product request (`VMI`), no user coordinates sent to DPC; raster cropped locally | Precipitation radar echoes within 25 km |
| GitHub (`api.github.com`, `raw.githubusercontent.com`) | Repository tree/bulletin paths, optional `GITHUB_TOKEN` (only to `api.github.com`) | DPC criticality bulletins |

> **Privacy note:** Using aliases in `config.local.yaml` keeps location names out of LLM prompts, but coordinates are still transmitted over HTTPS to upstream weather APIs (for example, Open-Meteo documents short-term request logging in its [Terms](https://open-meteo.com/en/terms)).

## Local Storage

- `config.local.yaml`: store private aliases/routes here only (gitignored). Restrict permissions (`chmod 600 config.local.yaml`).
- SQLite cache (`.cache/po_valley_meteo.db` or configured `cache.db_path`): stores cached upstream responses and optional commute `briefing_history` (90-day retention, expired cache purged automatically).
- Never commit `config.local.yaml`, `.env`, `*.db*`, or tokens.

## Reporting a Vulnerability

If you discover a security issue (e.g., secret leakage, SSRF/redirect bypass, YAML/TIFF parser DoS, or unsafe input handling), please **do not** open a public issue with exploit details. Report it privately via GitHub Security Advisories on this repository once enabled, or contact the maintainer privately before public disclosure.

## Supported Versions

Only the latest minor release (`0.2.x`) receives security and upstream-compatibility fixes.
