"""Offline acceptance checks for the upstream-hardening branch.

Run from the project root using
    uv run --locked python -m pytest /path/to/test_pre_pr_review.py -q
These tests describe desired behaviour. The reviewed ZIP has known failures.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx

from po_valley_meteo import cli
from po_valley_meteo.sources import arpa_lombardia as arpa
from po_valley_meteo.sources import open_meteo as om
from po_valley_meteo.sources.http_logging import DiagnosticRetryAsyncClient

LAT, LON = 45.4642, 9.19
NOW = datetime(2026, 12, 27, 10, 45, 29, tzinfo=UTC)


class InterruptedBody(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> Any:
        yield b'{"partial":'
        raise httpx.ReadTimeout("")

    async def aclose(self) -> None:
        self.closed = True


def lam(precip: Any = 0.0, stamp: str = "2026-12-27T10:45") -> dict[str, Any]:
    return {
        "timezone": "UTC",
        "hourly": {
            "time": ["2026-12-27T10:00"],
            **{f"temperature_2m_{model}": [3.2] for model in om.LAM_MODELS},
        },
        "minutely_15": {"time": [stamp], "precipitation": [precip]},
    }


class UpstreamPrePR(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.calls = 0
        self.sleeps: list[float] = []
        self.events: list[Any] = []
        self.enterContext(patch.dict(os.environ, {"OPEN_METEO_API_KEY": ""}))

    async def _run_lam(self, *responses: httpx.Response) -> cli.SelfCheckReport:
        def reply(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            return responses[self.calls - 1]

        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        async with DiagnosticRetryAsyncClient(
            transport=httpx.MockTransport(reply),
            budget_s=60.0,
            jitter_fn=lambda lo, hi: 5.0,
            sleep_fn=sleep,
            timeout=10.0,
        ) as client:
            result = await om.fetch_short_range_lam(
                LAT, LON, forecast_days=2, client=client, timeout=10.0
            )
            self.events = list(client.events)
        return cli.evaluate_self_check_report(
            [("open_meteo_lam", result, 0.0)], nowcast_ok=True, retry_events=self.events
        )

    async def test_control_successful_retry_after_broken_200_keeps_zero_rain(self) -> None:
        body = InterruptedBody()
        report = await self._run_lam(
            httpx.Response(200, stream=body), httpx.Response(200, json=lam())
        )
        self.assertEqual((self.calls, report.exit_code), (2, 0))
        self.assertTrue(body.closed)
        self.assertEqual([event.recovered for event in self.events], [True])

    async def test_no_retry_after_429_above_budget_even_when_body_times_out(self) -> None:
        body = InterruptedBody()
        report = await self._run_lam(
            httpx.Response(429, headers={"Retry-After": "120"}, stream=body),
            httpx.Response(200, json=lam()),
        )
        self.assertEqual((self.calls, self.sleeps, report.exit_code), (1, [], 1))
        self.assertTrue(body.closed)
        self.assertEqual(len(self.events), 1)
        self.assertTrue(self.events[0].budget_exhausted)

    async def test_no_retry_after_404_even_when_body_times_out(self) -> None:
        body = InterruptedBody()
        report = await self._run_lam(
            httpx.Response(404, stream=body), httpx.Response(200, json=lam())
        )
        self.assertEqual((self.calls, self.sleeps, report.exit_code), (1, [], 1))
        self.assertTrue(body.closed)

    async def test_503_then_404_is_not_recovery(self) -> None:
        report = await self._run_lam(httpx.Response(503), httpx.Response(404))
        self.assertEqual((self.calls, report.exit_code), (2, 1))
        self.assertEqual([event.recovered for event in self.events], [False])

    async def test_terminal_503_has_one_event_even_when_body_times_out(self) -> None:
        body = InterruptedBody()
        report = await self._run_lam(httpx.Response(503), httpx.Response(503, stream=body))
        self.assertEqual((self.calls, report.exit_code), (2, 1))
        self.assertTrue(body.closed)
        self.assertEqual(len(self.events), 1)

    async def test_boolean_is_not_a_precipitation_measurement(self) -> None:
        _, summary = await self._strict_summary(payload=lam(False))
        self.assertIn("| `open_meteo_lam` | **FAIL** | `contract`", summary)

    async def test_date_only_is_not_a_15_minute_timestamp(self) -> None:
        _, summary = await self._strict_summary(payload=lam(0.0, "2026-12-27"))
        self.assertIn("| `open_meteo_lam` | **FAIL** | `contract`", summary)

    async def _arpa(self, row: dict[str, Any]) -> arpa.ArpaWeatherContractResult:
        stations = [
            {
                "idstazione": "620",
                "nomestazione": "Brera",
                "idsensore": "5897",
                "tipologia": "Temperatura",
                "lat": LAT,
                "lng": LON,
            }
        ]

        def reply(request: httpx.Request) -> httpx.Response:
            payload = stations if request.url.path.endswith("nf78-nj6b.json") else [row]
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            return await arpa.probe_arpa_weather_contract(LAT, LON, now=NOW, client=client)

    async def test_missing_arpa_status_and_operator_do_not_pass(self) -> None:
        result = await self._arpa(
            {"idsensore": "5897", "data": "2026-12-27T11:00:00", "valore": "1.3"}
        )
        self.assertEqual((result.status, result.reason), ("fail", "contract"))

    async def test_boolean_is_not_an_arpa_measurement(self) -> None:
        result = await self._arpa(
            {
                "idsensore": "5897",
                "data": "2026-12-27T11:00:00",
                "valore": False,
                "stato": "VA",
                "idoperatore": "1",
            }
        )
        self.assertEqual((result.status, result.reason), ("fail", "contract"))

    def test_generic_exception_is_not_echoed_to_report(self) -> None:
        marker = "FICTITIOUS_TEST_MARKER"
        report = cli.evaluate_self_check_report(
            [("open_meteo_lam", ValueError("invalid input " + marker), 0.0)], nowcast_ok=True
        )
        self.assertEqual(report.exit_code, 1)
        self.assertNotIn(marker, cli.format_step_summary(report) + str(report.failures))

    async def test_cams_zero_guard_does_not_log_coordinate_key(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            pm = 15.0 if request.url.params.get("domains") == "cams_global" else 0.0
            return httpx.Response(
                200, json={"hourly": {"time": ["2026-12-27T10:00Z"], "pm2_5": [pm]}}
            )

        logs = io.StringIO()
        logger = logging.getLogger(om.__name__)
        handler = logging.StreamHandler(logs)
        logger.addHandler(handler)
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                await om.fetch_cams_air_quality(LAT, LON, client=client, now=NOW)
        finally:
            logger.removeHandler(handler)
        self.assertNotIn("45.464,9.190", logs.getvalue())

    def test_no_model_inventory_for_transport_failure(self) -> None:
        value = om.LongRangeResult(degraded=True, failure_kind="transport")
        report = cli.evaluate_self_check_report(
            [("open_meteo_global", value, 0.0)], nowcast_ok=True
        )
        self.assertEqual(report.exit_code, 1)
        self.assertNotIn("missing=", cli.format_step_summary(report))

    async def _strict_summary(
        self, payload: dict[str, Any] | None = None
    ) -> tuple[int, str]:
        from po_valley_meteo.models import NowcastOutput

        nowcast = (
            AsyncMock(side_effect=ValueError("test"))
            if payload is None
            else AsyncMock(return_value=NowcastOutput(status="ok", location="milano_centro"))
        )

        # Keep all outbound requests inside the mock transport, including accidental ones.
        original_client = httpx.AsyncClient

        def reply(request: httpx.Request) -> httpx.Response:
            if payload is not None and "minutely_15" in request.url.params:
                return httpx.Response(200, json=payload)
            return httpx.Response(404)

        def client_factory(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(reply)
            return original_client(**kwargs)

        with tempfile.TemporaryDirectory() as folder:
            summary = Path(folder) / "summary.md"
            env = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_STEP_SUMMARY": str(summary),
                "PO_VALLEY_CONFIG": str(Path("config.example.yaml").resolve()),
            }
            with (
                patch.dict(os.environ, env),
                patch.object(cli, "now_utc", return_value=NOW),
                patch.object(cli, "run_nowcast_urban", nowcast),
                patch.object(httpx, "AsyncClient", side_effect=client_factory),
                redirect_stdout(io.StringIO()),
            ):
                async with DiagnosticRetryAsyncClient(
                    transport=httpx.MockTransport(reply), sleep_fn=lambda _: asyncio.sleep(0)
                ) as client:
                    code = await cli.run_self_check(
                        "milano_centro", strict=True, diagnostic_client=client
                    )
            return code, summary.read_text(encoding="utf-8")

    async def test_nowcast_exception_preserves_probe_report(self) -> None:
        code, text = await self._strict_summary()
        self.assertEqual(code, 1)
        self.assertIn("arpa_weather", text)
        self.assertIn("nowcast_urban", text)
        self.assertIn("FAIL", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
