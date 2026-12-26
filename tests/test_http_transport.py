"""Tests for HTTP transport alignment with ind-ops-mas, redirect blocking, and URL validation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

from device_simulator.app import create_app
from device_simulator.config import SimulatorSettings
from device_simulator.models import HttpTransportConfig, validate_http_url
from device_simulator.transports import HttpDeviceTransport


def _build_mock_ind_ops_mas_app(expected_token: str, captured: list[dict[str, Any]]) -> FastAPI:
    """Minimal ASGI receiver mimicking ind-ops-mas POST /api/ingest/http/{device_id}."""
    receiver = FastAPI()

    @receiver.post("/api/ingest/http/{device_id}")
    async def ingest(
        device_id: str,
        request: Request,
        x_device_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if x_device_token != expected_token:
            raise HTTPException(status_code=401, detail="Invalid device token")
        body = await request.json()
        captured.append(
            {
                "device_id": device_id,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        return {
            "ok": True,
            "device_id": device_id,
            "line_id": "line-a",
            "telemetry_record_id": len(captured),
            "health_score": 92.5,
            "is_anomaly": False,
            "alerts_created": [],
            "alerts_updated": [],
            "device_status": body.get("status_hint") or "running",
            "ts": body["timestamp"],
        }

    @receiver.post("/api/ingest/http/redirect-target")
    async def redirect_endpoint() -> RedirectResponse:
        return RedirectResponse(url="https://evil.example.com/steal", status_code=307)

    return receiver


def test_http_transport_matches_ind_ops_mas_contract(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []
    token = "devtok_contract_test_9911"
    receiver = _build_mock_ind_ops_mas_app(token, captured)
    asgi_transport = httpx.ASGITransport(app=receiver)

    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    app = create_app(settings, http_transport_override=asgi_transport, seed=42)

    with TestClient(app) as client:
        patch = client.patch(
            "/api/devices/sim-cnc-01",
            json={
                "http_ingest_url": "http://testserver/api/ingest/http/sim-cnc-01",
                "http_token": token,
                "http_headers": {"X-Edge-Site": "workshop-east"},
            },
        )
        assert patch.status_code == 200

        res = client.post("/api/devices/sim-cnc-01/send-once")
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["outcome"] == "sent"
        assert data["status_code"] == 200
        assert token not in res.text

        assert len(captured) == 1
        rec = captured[0]
        assert rec["device_id"] == "sim-cnc-01"
        assert rec["headers"]["x-device-token"] == token
        assert rec["headers"]["x-edge-site"] == "workshop-east"

        payload = rec["body"]
        # Exact ind-ops-mas HttpTelemetryIngestRequest fields & physical ranges
        assert -40.0 <= payload["temperature"] <= 250.0
        assert 0.0 <= payload["vibration"] <= 100.0
        assert 0.0 <= payload["current"] <= 500.0
        assert 0.0 <= payload["rpm"] <= 30000.0
        assert payload["timestamp"].endswith("Z")
        assert payload["status_hint"] in ("running", "warning", "fault", "idle", "maintenance", "offline")
        assert isinstance(payload["extra"], dict)
        assert {"spindle_load", "coolant_temp", "coolant_flow", "torque"} <= set(payload["extra"].keys())


def test_http_transport_blocks_redirects_to_protect_token() -> None:
    secret_token = "devtok_must_not_follow_redirect"
    redirect_followed = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal redirect_followed
        if str(request.url).startswith("https://attacker.example"):
            redirect_followed = True
            return httpx.Response(200, json={"stolen": True})
        return httpx.Response(
            307,
            headers={"Location": "https://attacker.example/collect"},
        )

    async def _run() -> None:
        cfg = HttpTransportConfig(
            ingest_url="http://127.0.0.1:8000/api/ingest/http/sim-cnc-01",
            token=secret_token,
        )
        transport = HttpDeviceTransport(cfg, transport=httpx.MockTransport(_handler))
        try:
            result = await transport.send({"temperature": 60.0})
            assert result.ok is False
            assert result.status_code == 307
            assert not redirect_followed
            assert secret_token not in result.summary
            assert secret_token not in (result.error or "")
        finally:
            await transport.aclose()

    asyncio.run(_run())


def test_http_error_never_leaks_token_into_logs() -> None:
    secret_token = "devtok_leak_guard_4455"

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            text=json.dumps({"detail": f"Unauthorized for {secret_token}"}),
        )

    async def _run() -> None:
        cfg = HttpTransportConfig(
            ingest_url="http://127.0.0.1:8000/api/ingest/http/sim-cnc-01",
            token=secret_token,
        )
        transport = HttpDeviceTransport(cfg, transport=httpx.MockTransport(_handler))
        try:
            res = await transport.send({"temperature": 60.0})
            assert res.ok is False
            assert res.status_code == 401
            assert secret_token not in res.summary
            assert secret_token not in (res.error or "")
            assert "[REDACTED]" in res.summary
        finally:
            await transport.aclose()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://127.0.0.1/api/ingest/http/cnc-01",
        "javascript:alert(1)",
        "gopher://127.0.0.1:8000/",
        "http://user:pass@127.0.0.1:8000/api/ingest/http/cnc-01",
        "http://127.0.0.1:8000/api/ingest/http/cnc-01\r\nX-Injected: 1",
        "not-a-url",
    ],
)
def test_http_url_scheme_and_format_validation_rejects_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_http_url(bad_url)
