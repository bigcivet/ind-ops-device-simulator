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


def test_http_bounded_streaming_response_caps_memory() -> None:
    chunks_yielded = 0

    class _OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal chunks_yielded
            # 32 chunks * 16 KiB = 512 KiB (> 64 KiB cap)
            for _ in range(32):
                chunks_yielded += 1
                yield b"A" * 16_384

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_OversizedStream())

    async def _run() -> None:
        cfg = HttpTransportConfig(
            ingest_url="http://127.0.0.1:8000/api/ingest/http/sim-cnc-01",
            token="devtok_stream_1234",
        )
        transport = HttpDeviceTransport(cfg, transport=httpx.MockTransport(_handler))
        try:
            res = await transport.send({"temperature": 55.0})
            assert res.ok is True
            assert res.status_code == 200
            assert "截断" in res.summary
            assert chunks_yielded <= 6  # stopped right at 64 KiB boundary
        finally:
            await transport.aclose()

    asyncio.run(_run())


def test_http_sensitive_headers_dedup_redaction_and_non_destructive_edit(tmp_path: Path) -> None:
    captured_requests: list[httpx.Request] = []
    auth_secret = "Bearer super_secret_auth_token_7788"

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        if request.url.path.endswith("/fail401"):
            return httpx.Response(401, text=f"Rejected header: {auth_secret}")
        return httpx.Response(200, json={"ok": True, "health_score": 95.0, "device_status": "running"})

    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    app = create_app(settings, http_transport_override=httpx.MockTransport(_handler))

    with TestClient(app) as client:
        # Configure lowercase x-device-token alongside http_token and Authorization
        patch = client.patch(
            "/api/devices/sim-cnc-01",
            json={
                "http_ingest_url": "http://127.0.0.1:8000/api/ingest/http/sim-cnc-01",
                "http_token": "devtok_authoritative_123",
                "http_headers": {
                    "x-device-token": "stale_lowercase_dup",
                    "Authorization": auth_secret,
                    "X-Site": "hall-1",
                },
            },
        )
        assert patch.status_code == 200
        masked_headers = patch.json()["http"]["headers"]
        assert "super_secret_auth_token_7788" not in patch.text

        # Send once: verify no duplicate x-device-token and authoritative token wins
        r1 = client.post("/api/devices/sim-cnc-01/send-once")
        assert r1.status_code == 200
        req1 = captured_requests[-1]
        token_headers = [v for k, v in req1.headers.raw if k.lower() == b"x-device-token"]
        assert token_headers == [b"devtok_authoritative_123"]
        assert req1.headers["authorization"] == auth_secret

        # Edit another field AND submit back masked headers (simulating UI form save) -> real Authorization preserved!
        patch2 = client.patch(
            "/api/devices/sim-cnc-01",
            json={
                "name": "CNC Renamed",
                "http_headers": masked_headers,
            },
        )
        assert patch2.status_code == 200
        client.post("/api/devices/sim-cnc-01/send-once")
        assert captured_requests[-1].headers["authorization"] == auth_secret

        # Remote 401 echoing Authorization must be redacted in response summary & logs
        client.patch(
            "/api/devices/sim-cnc-01",
            json={"http_ingest_url": "http://127.0.0.1:8000/api/ingest/http/fail401"},
        )
        r_fail = client.post("/api/devices/sim-cnc-01/send-once")
        assert r_fail.status_code == 200
        assert r_fail.json()["ok"] is False
        assert "super_secret_auth_token_7788" not in r_fail.text
        assert "[REDACTED]" in r_fail.json()["summary"]
        logs_text = client.get("/api/logs").text
        assert "super_secret_auth_token_7788" not in logs_text


@pytest.mark.parametrize(
    "payload",
    [
        {"http_token": "tok_trailing_crlf\r\n"},
        {"http_token": "tok_inline\nX-Evil: 1"},
        {"http_token": "tok_non_ascii_中文"},
        {"http_headers": {"X-Test": "val_trailing_crlf\r\n"}},
        {"http_headers": {"X-Test\r\n": "val"}},
        {"http_headers": {f"X-H-{i}": "v" for i in range(33)}},
    ],
)
def test_http_token_and_header_crlf_and_limit_validation_returns_422(
    tmp_path: Path,
    payload: dict[str, Any],
) -> None:
    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    with TestClient(create_app(settings)) as client:
        resp = client.patch("/api/devices/sim-cnc-01", json=payload)
        assert resp.status_code == 422
