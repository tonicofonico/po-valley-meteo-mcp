"""Logging setup and live self-check CLI diagnostics."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import sys
import time as time_mod
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import AsyncCache
from po_valley_meteo.config import load_config
from po_valley_meteo.formatter import to_compact_json
from po_valley_meteo.models import MinutelySlot
from po_valley_meteo.sources.arpa_lombardia import (
    ArpaWeatherContractResult,
    fetch_arpa_air_quality,
    fetch_arpa_weather,
    probe_arpa_weather_contract,
)
from po_valley_meteo.sources.dpc_alerts import fetch_dpc_alerts
from po_valley_meteo.sources.dpc_radar import fetch_dpc_radar
from po_valley_meteo.sources.http_logging import (
    DiagnosticRetryAsyncClient,
    RetryEvent,
    format_safe_error,
)
from po_valley_meteo.sources.metar import fetch_nearest_metar
from po_valley_meteo.sources.open_meteo import (
    LAM_MODELS,
    LONG_RANGE_MODELS,
    fetch_cams_air_quality,
    fetch_long_range_global,
    fetch_short_range_lam,
)
from po_valley_meteo.tools.common import ROME_TZ, now_utc, parse_iso_utc, resolve_place
from po_valley_meteo.tools.nowcast import run_nowcast_urban

DIAGNOSTIC_OPEN_METEO_TIMEOUT = 10.0
_QUERY_REDACT_RE = re.compile(r"\?[^\s'\"<>]+")

CheckStatus = Literal["ok", "warn", "fail"]


@dataclass
class ProbeOutcome:
    """Single source-of-truth outcome for a diagnostic probe."""

    label: str
    status: CheckStatus
    reason: str
    summary: str
    duration_ms: float


@dataclass
class SelfCheckReport:
    """Unified evaluation backing stdout, Actions annotations, step summary, and exit code."""

    outcomes: list[ProbeOutcome]
    warnings: list[str]
    failures: list[str]
    retry_events: list[RetryEvent] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return 1 if self.failures else 0


def configure_logging() -> None:
    """Configure warning-level logging strictly on stderr (stdout is reserved for MCP stdio)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _is_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _has_finite_any(*values: Any) -> bool:
    return any(_is_finite(v) for v in values)


def _has_valid_minutely_precip(slots: Sequence[MinutelySlot]) -> bool:
    """Return True iff at least one slot has a valid timestamp and finite precip_mm (0.0 ok)."""
    for slot in slots:
        if (
            re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", slot.time)
            and parse_iso_utc(slot.time) is not None
            and _is_finite(slot.precip_mm)
        ):
            return True
    return False


def _sanitize_text(text: str) -> str:
    return _QUERY_REDACT_RE.sub("?<redacted>", text)


def _escape_actions_value(text: str) -> str:
    safe = _sanitize_text(text)
    return safe.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_md_cell(text: str) -> str:
    safe = _sanitize_text(text).replace("\r", " ").replace("\n", " ")
    return safe.replace("|", "\\|")


def _format_arpa_contract_detail(res: ArpaWeatherContractResult) -> str:
    parts: list[str] = [f"reason={res.reason}"]
    if res.station_name:
        parts.append(f"station={res.station_name}")
    if res.metric:
        val_txt = f"{res.value}" if res.value is not None else "null"
        parts.append(f"{res.metric}={val_txt}")
    if res.observed_at:
        parts.append(f"at={res.observed_at}")
    if res.age_minutes is not None:
        parts.append(f"age={res.age_minutes:.1f}m")
    if res.detail:
        parts.append(res.detail)
    return ", ".join(parts)


def evaluate_self_check_report(
    probes: list[tuple[str, Any, float]],
    *,
    nowcast_ok: bool,
    nowcast_ms: float = 0.0,
    nowcast_bytes: int = 0,
    nowcast_status: str = "ok",
    nowcast_error: str | None = None,
    retry_events: Sequence[RetryEvent] = (),
) -> SelfCheckReport:
    """Evaluate all diagnostic probes into one unified report for strict mode."""
    outcomes: list[ProbeOutcome] = []
    warnings: list[str] = []
    failures: list[str] = []

    for label, val, ms in probes:
        if isinstance(val, Exception):
            safe_err = format_safe_error(val)
            msg = f"{label}: {safe_err}"
            failures.append(msg)
            outcomes.append(ProbeOutcome(label, "fail", "exception", safe_err, ms))
            continue

        if label == "arpa_weather":
            if isinstance(val, ArpaWeatherContractResult):
                detail = _format_arpa_contract_detail(val)
                outcomes.append(ProbeOutcome(label, val.status, val.reason, detail, ms))
                if val.status == "warn":
                    warnings.append(f"arpa_weather: {detail}")
                elif val.status == "fail":
                    failures.append(f"arpa_weather: {detail}")
            else:
                probe_fails: list[str] = []
                if val.src != "arpa":
                    probe_fails.append(f"arpa_weather: expected src='arpa', got {val.src!r}")
                elif not _has_finite_any(val.temp_c, val.rh_pct, val.precip_mm):
                    probe_fails.append("arpa_weather: missing finite temp_c, rh_pct, and precip_mm")
                summary = f"src={val.src}, temp={val.temp_c}, station={val.station_name}"
                if probe_fails:
                    failures.extend(probe_fails)
                    outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
                else:
                    outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "arpa_air":
            probe_fails = []
            if val.src != "arpa":
                probe_fails.append(f"arpa_air: expected src='arpa', got {val.src!r}")
            elif not _has_finite_any(val.pm25, val.pm10, val.no2, val.o3):
                probe_fails.append("arpa_air: missing finite pm25, pm10, no2, and o3")
            summary = f"src={val.src}, pm25={val.pm25}, pm10={val.pm10}"
            if probe_fails:
                failures.extend(probe_fails)
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            else:
                outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "dpc_radar":
            summary = f"status={val.status}, active={val.active}, cls={val.intensity_class}"
            if val.status != "ok":
                failures.append(f"dpc_radar: status={val.status!r} (expected 'ok')")
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            else:
                outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "dpc_alerts":
            summary = (
                f"zone={val.zone}, level={val.level}, token_expired={val.github_token_expired}"
            )
            if val.status != "ok":
                failures.append(f"dpc_alerts: status={val.status!r} (expected 'ok')")
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            elif val.stale:
                failures.append("dpc_alerts: stale=True")
                outcomes.append(ProbeOutcome(label, "fail", "stale", summary, ms))
            else:
                outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "open_meteo_lam":
            summary = f"models={list(val.models.keys())}, slots15={len(val.minutely_15)}"
            if val.failure_kind == "contract":
                failures.append(
                    "open_meteo_lam: contract failure (invalid JSON or unexpected payload)"
                )
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            elif val.failure_kind == "transport" or (
                val.degraded and not val.models and not val.minutely_15
            ):
                failures.append("open_meteo_lam: transport failure (degraded=True)")
                outcomes.append(ProbeOutcome(label, "fail", "transport", summary, ms))
            else:
                probe_fails = []
                if val.degraded:
                    probe_fails.append("open_meteo_lam: degraded=True")
                if not val.minutely_15:
                    probe_fails.append("open_meteo_lam: empty minutely_15 series")
                elif not _has_valid_minutely_precip(val.minutely_15):
                    probe_fails.append(
                        "open_meteo_lam: minutely_15 missing valid timestamp with finite precip_mm"
                    )
                for model in LAM_MODELS:
                    pts = val.models.get(model)
                    if not pts or not any(_has_finite_any(p.temp_c, p.precip_mm) for p in pts):
                        probe_fails.append(f"open_meteo_lam: model '{model}' missing or all-null")
                if probe_fails:
                    failures.extend(probe_fails)
                    reason = "transport" if val.degraded else "contract"
                    outcomes.append(ProbeOutcome(label, "fail", reason, summary, ms))
                else:
                    outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "open_meteo_global":
            missing_daily = [m for m in LONG_RANGE_MODELS if m not in val.daily_models]
            missing_hourly = [m for m in LONG_RANGE_MODELS if m not in val.hourly_models]
            missing = sorted(set(missing_daily + missing_hourly))
            extra = f", missing={missing}" if missing else ""
            summary = f"models={list(val.daily_models.keys())}, days={len(val.days)}{extra}"
            if val.failure_kind == "contract":
                failures.append(
                    "open_meteo_global: contract failure (invalid JSON or unexpected payload)"
                )
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            elif val.failure_kind == "transport" or (
                val.degraded and not val.days and not val.daily_models and not val.hourly_models
            ):
                summary = "transport failure, models not evaluated"
                failures.append("open_meteo_global: transport failure (degraded=True)")
                outcomes.append(ProbeOutcome(label, "fail", "transport", summary, ms))
            else:
                probe_fails = []
                if val.degraded:
                    probe_fails.append("open_meteo_global: degraded=True")
                if not val.days:
                    probe_fails.append("open_meteo_global: empty days summary")
                for model in LONG_RANGE_MODELS:
                    daily_pts = val.daily_models.get(model)
                    if not daily_pts or not any(
                        _has_finite_any(d.temp_min_c, d.temp_max_c, d.precip_sum_mm)
                        for d in daily_pts
                    ):
                        probe_fails.append(
                            f"open_meteo_global: daily model '{model}' missing or all-null"
                        )
                    hourly_pts = val.hourly_models.get(model)
                    if not hourly_pts or not any(
                        _has_finite_any(p.temp_c, p.precip_mm) for p in hourly_pts
                    ):
                        probe_fails.append(
                            f"open_meteo_global: hourly model '{model}' missing or all-null"
                        )
                if probe_fails:
                    failures.extend(probe_fails)
                    reason = "transport" if val.degraded else "contract"
                    outcomes.append(ProbeOutcome(label, "fail", reason, summary, ms))
                else:
                    outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "cams_aq":
            cur = val.current
            pm25_v = cur.pm25 if cur else None
            aod_v = cur.aod if cur else None
            summary = f"pm25={pm25_v}, aod={aod_v}"
            if val.failure_kind == "contract":
                failures.append("cams_aq: contract failure (invalid JSON or unexpected payload)")
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            elif val.failure_kind == "transport" or (val.degraded and cur is None):
                failures.append("cams_aq: transport failure (degraded=True)")
                outcomes.append(ProbeOutcome(label, "fail", "transport", summary, ms))
            elif val.degraded:
                failures.append("cams_aq: degraded=True")
                outcomes.append(ProbeOutcome(label, "fail", "transport", summary, ms))
            elif cur is None:
                failures.append("cams_aq: current=None")
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            elif not _has_finite_any(cur.pm25, cur.pm10, cur.aod):
                failures.append("cams_aq: current missing finite pm25, pm10, and aod")
                outcomes.append(ProbeOutcome(label, "fail", "contract", summary, ms))
            else:
                outcomes.append(ProbeOutcome(label, "ok", "ok", summary, ms))

        elif label == "metar":
            if val is None:
                failures.append("metar: observation is None")
                outcomes.append(
                    ProbeOutcome(label, "fail", "no_data", "no airport within 20km or empty", ms)
                )
            elif not _has_finite_any(val.visibility_m, val.temp_c):
                failures.append("metar: missing finite visibility_m and temp_c")
                outcomes.append(
                    ProbeOutcome(
                        label,
                        "fail",
                        "contract",
                        f"icao={val.icao}, vis_m={val.visibility_m}, fog={val.has_fog}",
                        ms,
                    )
                )
            else:
                outcomes.append(
                    ProbeOutcome(
                        label,
                        "ok",
                        "ok",
                        f"icao={val.icao}, vis_m={val.visibility_m}, fog={val.has_fog}",
                        ms,
                    )
                )

    nc_summary = f"status={nowcast_status}, bytes={nowcast_bytes}/1200"
    if nowcast_error is not None:
        failures.append(f"nowcast_urban: {nowcast_error}")
        outcomes.append(
            ProbeOutcome("nowcast_urban", "fail", "exception", nowcast_error, nowcast_ms)
        )
    elif not nowcast_ok:
        failures.append("nowcast_urban: status != 'ok' or payload > 1200 bytes")
        outcomes.append(ProbeOutcome("nowcast_urban", "fail", "contract", nc_summary, nowcast_ms))
    else:
        outcomes.append(ProbeOutcome("nowcast_urban", "ok", "ok", nc_summary, nowcast_ms))

    return SelfCheckReport(
        outcomes=outcomes,
        warnings=warnings,
        failures=failures,
        retry_events=list(retry_events),
    )


def evaluate_self_check_strict(
    probes: list[tuple[str, Any, float]], *, nowcast_ok: bool
) -> list[str]:
    """Return explicit contract violation messages for all probes under --strict mode."""
    return evaluate_self_check_report(probes, nowcast_ok=nowcast_ok).failures


def format_step_summary(report: SelfCheckReport) -> str:
    """Render a sanitized Markdown summary table for GITHUB_STEP_SUMMARY."""
    lines = [
        "### Upstream Contract Check",
        "",
        "| Probe | Status | Reason | Detail | Latency (ms) |",
        "| :--- | :--- | :--- | :--- | ---: |",
    ]
    for item in report.outcomes:
        tag = item.status.upper()
        lines.append(
            f"| `{_escape_md_cell(item.label)}` | **{tag}** | `{_escape_md_cell(item.reason)}` "
            f"| {_escape_md_cell(item.summary)} | {item.duration_ms:.0f} |"
        )
    if report.retry_events:
        lines.extend(["", "#### Diagnostic HTTP Retries", ""])
        for ev in report.retry_events:
            outcome = "recovered" if ev.recovered else (
                "skipped_budget" if ev.budget_exhausted else "exhausted"
            )
            lines.append(
                f"- `{_escape_md_cell(ev.target)}`: {outcome} "
                f"(attempts={ev.attempts}, first_error=`{_escape_md_cell(ev.first_error)}`, "
                f"final=`{_escape_md_cell(ev.final_status)}`)"
            )
    lines.append("")
    return "\n".join(lines)


def _emit_actions_outputs(report: SelfCheckReport) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for item in report.outcomes:
            if item.status == "warn":
                title = _escape_actions_value(f"Upstream {item.reason}")
                body = _escape_actions_value(f"{item.label}: {item.summary}")
                print(f"::warning title={title}::{body}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as fh:
                fh.write(format_step_summary(report))
        except OSError as exc:
            logging.getLogger(__name__).warning(
                "Could not write GITHUB_STEP_SUMMARY: %s", type(exc).__name__
            )


async def run_self_check(
    location: str | None = None,
    *,
    strict: bool = False,
    diagnostic_transport: httpx.AsyncBaseTransport | None = None,
    diagnostic_client: DiagnosticRetryAsyncClient | None = None,
) -> int:
    """Run live connectivity & schema smoke checks against upstream sources."""
    cfg = load_config()
    loc_name = location.strip() if location and location.strip() else cfg.default_location
    now_utc_dt = now_utc()
    now_rome_dt = now_utc_dt.astimezone(ROME_TZ)

    async def _probe(label: str, coro: Any) -> tuple[str, Any, float]:
        t0 = time_mod.perf_counter()
        try:
            val = await coro
            return label, val, (time_mod.perf_counter() - t0) * 1000.0
        except Exception as exc:  # noqa: BLE001
            return label, exc, (time_mod.perf_counter() - t0) * 1000.0

    if strict:
        owns_diag_client = diagnostic_client is None
        diag_client = diagnostic_client or DiagnosticRetryAsyncClient(
            timeout=6.0,
            transport=diagnostic_transport,
            headers={"User-Agent": HTTP_USER_AGENT},
        )
        try:
            async with AsyncCache(":memory:") as diag_cache:
                coords = await resolve_place(loc_name, cfg, cache=diag_cache, client=diag_client)
                print(f"Target: {coords.name or loc_name} ({coords.lat:.4f}, {coords.lon:.4f})")

                probes = list(
                    await asyncio.gather(
                        _probe(
                            "arpa_weather",
                            probe_arpa_weather_contract(
                                coords.lat, coords.lon, client=diag_client, now=now_utc_dt
                            ),
                        ),
                        _probe(
                            "arpa_air",
                            fetch_arpa_air_quality(
                                coords.lat,
                                coords.lon,
                                cache=diag_cache,
                                client=diag_client,
                                now=now_utc_dt,
                            ),
                        ),
                        _probe(
                            "dpc_radar",
                            fetch_dpc_radar(
                                coords.lat,
                                coords.lon,
                                cache=diag_cache,
                                client=diag_client,
                                now=now_utc_dt,
                            ),
                        ),
                        _probe(
                            "dpc_alerts",
                            fetch_dpc_alerts(
                                coords.dpc_zone,
                                lat=coords.lat,
                                lon=coords.lon,
                                place_name=coords.name,
                                target_date=now_rome_dt.date(),
                                cache=diag_cache,
                                client=diag_client,
                            ),
                        ),
                        _probe(
                            "open_meteo_lam",
                            fetch_short_range_lam(
                                coords.lat,
                                coords.lon,
                                forecast_days=2,
                                strict_precip=True,
                                cache=diag_cache,
                                client=diag_client,
                                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
                            ),
                        ),
                        _probe(
                            "open_meteo_global",
                            fetch_long_range_global(
                                coords.lat,
                                coords.lon,
                                forecast_days=5,
                                cache=diag_cache,
                                client=diag_client,
                                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
                            ),
                        ),
                        _probe(
                            "cams_aq",
                            fetch_cams_air_quality(
                                coords.lat,
                                coords.lon,
                                forecast_days=2,
                                cache=diag_cache,
                                client=diag_client,
                                now=now_utc_dt,
                                timeout=DIAGNOSTIC_OPEN_METEO_TIMEOUT,
                            ),
                        ),
                        _probe(
                            "metar",
                            fetch_nearest_metar(
                                coords.lat, coords.lon, cache=diag_cache, client=diag_client
                            ),
                        ),
                    )
                )
        finally:
            retry_events = list(diag_client.events)
            if owns_diag_client:
                await diag_client.aclose()

        # Run nowcast_urban on a fresh cache and plain client (never sharing diagnostic retry/cache)
        t0 = time_mod.perf_counter()
        nowcast_error: str | None = None
        nowcast_status: str
        try:
            async with (
                AsyncCache(":memory:") as nc_cache,
                httpx.AsyncClient(
                    timeout=6.0,
                    headers={"User-Agent": HTTP_USER_AGENT},
                ) as nc_client,
            ):
                nowcast = await run_nowcast_urban(
                    loc_name, config=cfg, cache=nc_cache, client=nc_client, now=now_utc_dt
                )
            payload = to_compact_json(nowcast)
            nowcast_status = nowcast.status or "unknown"
        except Exception as exc:  # noqa: BLE001
            # Preserve the eight completed probes. Never include a raw exception string.
            nowcast_error = type(exc).__name__
            nowcast_status = "error"
            payload = ""
        nc_ms = (time_mod.perf_counter() - t0) * 1000.0
        nowcast_ok = nowcast_status == "ok" and len(payload) <= 1200

        report = evaluate_self_check_report(
            probes,
            nowcast_ok=nowcast_ok,
            nowcast_ms=nc_ms,
            nowcast_bytes=len(payload),
            nowcast_status=nowcast_status,
            nowcast_error=nowcast_error,
            retry_events=retry_events,
        )
        for item in report.outcomes:
            tag = "OK  " if item.status == "ok" else ("WARN" if item.status == "warn" else "ERR ")
            print(f"  [{tag}] {item.label:<18} ({item.duration_ms:6.0f} ms) -> {item.summary}")
        if report.retry_events:
            print("DIAGNOSTIC RETRIES:")
            for ev in report.retry_events:
                state = "recovered" if ev.recovered else (
                    "skipped_budget" if ev.budget_exhausted else "exhausted"
                )
                print(
                    f"  - {ev.target}: {state} (attempts={ev.attempts}, "
                    f"first_error={ev.first_error}, final={ev.final_status})"
                )
        if report.warnings:
            print(f"STRICT CHECK WARNINGS ({len(report.warnings)}):")
            for line in report.warnings:
                print(f"  - {line}")
        if report.failures:
            print(f"STRICT CHECK FAILED ({len(report.failures)} issue(s)):")
            for line in report.failures:
                print(f"  - {line}")
        _emit_actions_outputs(report)
        return report.exit_code

    # Non-strict mode: preserve exact previous semantics
    async with (
        AsyncCache(":memory:") as cache,
        httpx.AsyncClient(timeout=6.0, headers={"User-Agent": HTTP_USER_AGENT}) as client,
    ):
        coords = await resolve_place(loc_name, cfg, cache=cache, client=client)
        print(f"Target: {coords.name or loc_name} ({coords.lat:.4f}, {coords.lon:.4f})")

        probes = list(
            await asyncio.gather(
                _probe(
                    "arpa_weather",
                    fetch_arpa_weather(
                        coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
                    ),
                ),
                _probe(
                    "arpa_air",
                    fetch_arpa_air_quality(
                        coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
                    ),
                ),
                _probe(
                    "dpc_radar",
                    fetch_dpc_radar(
                        coords.lat, coords.lon, cache=cache, client=client, now=now_utc_dt
                    ),
                ),
                _probe(
                    "dpc_alerts",
                    fetch_dpc_alerts(
                        coords.dpc_zone,
                        lat=coords.lat,
                        lon=coords.lon,
                        place_name=coords.name,
                        target_date=now_rome_dt.date(),
                        cache=cache,
                        client=client,
                    ),
                ),
                _probe(
                    "open_meteo_lam",
                    fetch_short_range_lam(
                        coords.lat, coords.lon, forecast_days=2, cache=cache, client=client
                    ),
                ),
                _probe(
                    "open_meteo_global",
                    fetch_long_range_global(
                        coords.lat, coords.lon, forecast_days=5, cache=cache, client=client
                    ),
                ),
                _probe(
                    "cams_aq",
                    fetch_cams_air_quality(
                        coords.lat,
                        coords.lon,
                        forecast_days=2,
                        cache=cache,
                        client=client,
                        now=now_utc_dt,
                    ),
                ),
                _probe(
                    "metar",
                    fetch_nearest_metar(coords.lat, coords.lon, cache=cache, client=client),
                ),
            )
        )

        lam_ok = False
        for label, val, ms in probes:
            if isinstance(val, Exception):
                print(f"  [ERR ] {label:<18} ({ms:6.0f} ms) -> {format_safe_error(val)}")
            elif label == "arpa_weather":
                tag = "OK  " if val.src == "arpa" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"src={val.src}, temp={val.temp_c}, station={val.station_name}"
                )
            elif label == "arpa_air":
                tag = "OK  " if val.src == "arpa" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"src={val.src}, pm25={val.pm25}, pm10={val.pm10}"
                )
            elif label == "dpc_radar":
                tag = "OK  " if val.status != "unavailable" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"status={val.status}, active={val.active}, cls={val.intensity_class}"
                )
            elif label == "dpc_alerts":
                tag = "OK  " if val.status == "ok" else "WARN"
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"zone={val.zone}, level={val.level}, token_expired={val.github_token_expired}"
                )
            elif label == "open_meteo_lam":
                lam_ok = not val.degraded and bool(val.models)
                tag = "OK  " if lam_ok else "ERR "
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"models={list(val.models.keys())}, slots15={len(val.minutely_15)}"
                )
            elif label == "open_meteo_global":
                ec_ok = not val.degraded and bool(val.days)
                missing_daily = [m for m in LONG_RANGE_MODELS if m not in val.daily_models]
                missing_hourly = [m for m in LONG_RANGE_MODELS if m not in val.hourly_models]
                missing = sorted(set(missing_daily + missing_hourly))
                tag = "OK  " if ec_ok and not missing else ("WARN" if ec_ok else "ERR ")
                extra = f", missing={missing}" if missing else ""
                print(
                    f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> "
                    f"models={list(val.daily_models.keys())}, days={len(val.days)}{extra}"
                )
            elif label == "cams_aq":
                cams_ok = not val.degraded and val.current is not None
                tag = "OK  " if cams_ok else "WARN"
                pm25_v = val.current.pm25 if val.current else None
                aod_v = val.current.aod if val.current else None
                print(f"  [{tag}] {label:<18} ({ms:6.0f} ms) -> pm25={pm25_v}, aod={aod_v}")
            elif label == "metar":
                if val is None:
                    print(f"  [INFO] {label:<18} ({ms:6.0f} ms) -> no airport within 20km or empty")
                else:
                    print(
                        f"  [OK  ] {label:<18} ({ms:6.0f} ms) -> "
                        f"icao={val.icao}, vis_m={val.visibility_m}, fog={val.has_fog}"
                    )

        t0 = time_mod.perf_counter()
        nowcast = await run_nowcast_urban(
            loc_name, config=cfg, cache=cache, client=client, now=now_utc_dt
        )
        payload = to_compact_json(nowcast)
        nc_ms = (time_mod.perf_counter() - t0) * 1000.0
        budget_ok = len(payload) <= 1200
        nowcast_ok = nowcast.status == "ok" and budget_ok
        print(
            f"  [{'OK  ' if nowcast_ok else 'ERR '}] {'nowcast_urban':<18} ({nc_ms:6.0f} ms) -> "
            f"status={nowcast.status}, bytes={len(payload)}/1200"
        )
        return 0 if (lam_ok and nowcast_ok) else 1
