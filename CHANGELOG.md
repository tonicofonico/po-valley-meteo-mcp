# Changelog

All notable changes to `po-valley-meteo-mcp` are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/).

## [0.2.1] - 2026-12-27

### Changed
- **Project rename:** renamed repository, Python package, CLI script, and env var from `padana-meteo-mcp` to `po-valley-meteo-mcp` (`po_valley_meteo`, `po-valley-meteo`, `PO_VALLEY_CONFIG`, `forecast_multi`, `detect_microclimate_flags`, `PO_VALLEY_AIRPORTS`).
- **Dependency bounds & security:** tightened runtime constraints to `fastmcp>=4.2.11,<5` and `pydantic>=2.12,<3` and upgraded `fastmcp`/`fastmcp-slim` to `4.2.11` in `uv.lock`.
- **Hardened CI & Dependabot:** pinned GitHub Actions by commit SHA (`persist-credentials: false`, `require-checksums: true`), added Python `3.12`/`3.14` matrix, `uv sync --locked --dev`, `uv build --no-sources`, and configured `.github/dependabot.yml` (`uv` weekly grouped, `github-actions` monthly, 7-day cooldown).

### Added
- **Strict upstream contract check:** added `--strict` to `po-valley-meteo --self-check` (verifying all 8 probes and all 4 global models including `ecmwf_aifs025_single` against all-null payloads) plus a separate daily `.github/workflows/upstream-check.yml` workflow (`09:17 UTC`).
- **Discovery & community polish:** added PEP 639 metadata (`license`, `authors`, `keywords`, `classifiers`, `[project.urls]`), GitHub YAML Issue Templates (`bug_report`, `upstream_drift`, `feature_request`), `MCP stdio` badge, compact JSON output example, and Mermaid architecture diagrams in both `README.md` and `README.it.md`.

### Security
- **DPC radar log sanitization:** stripped URL query parameters (such as presigned S3 signatures) from warning logs in `dpc_radar.py`.

## [0.2.0] - 2026-12-26

### Added
- **Modular architecture:** split monolithic `server.py` into `runtime.py`, `cli.py`, `tools/{common,nowcast,commute,forecast,outing}.py`, keeping `server.py` as a thin FastMCP entrypoint.
- **Strict type checking:** added `mypy` (`src` and `tests`) to dev dependencies and GitHub Actions CI.
- **4-model global ensemble (days 4–10):** replaced single-model ECMWF with a single-request Open-Meteo call blending `ecmwf_ifs025` (0.35), `ecmwf_aifs025_single` (0.25), `icon_global` (0.25), and `gfs_global` (0.15) with per-field weight renormalization, spread-based `confidence`, `models_count`, and `divergence_note` across `forecast_multi` and `outing_compare`.
- **Built-in default configuration** for zero-file `uvx` execution (explicit missing `PO_VALLEY_CONFIG` still fails loudly with `FileNotFoundError`).
- **DPC partial alert coverage indicator:** added `alerts_dpc_coverage: "partial"` on `forecast_multi` and `outing_compare` when today is known and tomorrow's bulletin is not yet issued.
- **Formatter truncation transparency:** added `"truncated": true` whenever the `<= 1200`-char budget guard strips fields or days.
- **Open-Meteo endpoint & API key overrides:** optional `OPEN_METEO_API_URL`, `OPEN_METEO_AIR_QUALITY_URL`, `OPEN_METEO_GEOCODING_URL`, and `OPEN_METEO_API_KEY`.
- **Centralized `User-Agent`** header (`po-valley-meteo-mcp/0.2.0`) across all `httpx` clients.
- **Open-source documentation:** bilingual `README.md` (EN) + `README.it.md` (IT), `NOTICE`, `SECURITY.md`, `CHANGELOG.md`, and `.mypy_cache/` in `.gitignore`.

### Changed
- **Smarter `ARPA -> METAR` cascade:** prefers fresh METAR (`<= 45 min`, within 20 km) when ARPA ground telemetry is older than `90 min`.
- **Stricter DPC radar freshness:** reduced `MAX_RADAR_AGE_MINUTES` from `90` to `30` minutes.
- **Resilient config hot-reload:** malformed YAML updates log a warning on `stderr` and preserve the last valid config.
- **Formatter day-field compaction priority:** strips `models_count`, then `rain_prob_pct`, then `confidence` across days to preserve `confidence` longer under the 1200-char limit.
- **English JSON output strings:** translated `divergence_note`, `penalties`, and insufficient-data fallback flags to English for consistency with schema keys and flags.

## [0.1.1] - 2026-12-14

### Fixed
- Split ARPA Lombardia air quality queries into parallel daily PM (`<= 54h`) and hourly gas queries to prevent Socrata `$limit` truncation.
- Filtered ARPA weather queries server-side (`idoperatore in ('1','3','4')`, cutoff window, `$limit=2000`).
- Added live METAR ground fallback (`temp_c`, `dew_point_c`, wind) when ARPA weather is unavailable or stale.
- Added automatic `cams_europe == 0.0 -> cams_global` fallback and extra ECMWF hourly variables.
- Fixed UTC day-boundary truncation on day 3 / missing day 7 in `forecast_multi` and false `"alerts_dpc": "unknown"` when valid alerts exist.

## [0.1.0] - 2026-12-14

### Added
- Initial hardened FastMCP server with 4 tools (`nowcast_urban`, `commute_planner`, `forecast_multi`, `outing_compare`), shared SQLite WAL lifespan runtime, periodic cache purge, DPC manifest/zone caching with optional `GITHUB_TOKEN`, pure-Python GeoTIFF VMI radar decoder, `--self-check` CLI, offline `pytest` suite, opt-in `live` tests, and GitHub Actions CI.
