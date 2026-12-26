"""Tests for concurrent start/stop, hot-editing/deleting running devices, lifecycle cleanup & UI."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from device_simulator.app import create_app
from device_simulator.cli import build_parser
from device_simulator.config import SimulatorSettings
from device_simulator.engine import FleetManager
from tests.conftest import FakeMqttRecorder


def test_concurrent_start_stop_edit_protocol_switch_and_delete_cleanup(tmp_path: Path) -> None:
    async def _run() -> None:
        http_hits = 0

        def _handler(_request: httpx.Request) -> httpx.Response:
            nonlocal http_hits
            http_hits += 1
            return httpx.Response(200, json={"ok": True, "health_score": 96.0, "device_status": "running"})

        recorder = FakeMqttRecorder()
        manager = FleetManager(
            tmp_path / "fleet.json",
            http_transport_override=httpx.MockTransport(_handler),
            mqtt_client_factory=recorder,
            seed=42,
        )

        # Speed up intervals for fast async verification
        from device_simulator.models import DeviceUpdateRequest

        await manager.update_device("sim-cnc-01", DeviceUpdateRequest(interval_seconds=0.5))
        await manager.update_device("sim-comp-01", DeviceUpdateRequest(interval_seconds=0.5))

        # Concurrent start of the same device should be idempotent (single task)
        views = await asyncio.gather(
            manager.start_device("sim-cnc-01"),
            manager.start_device("sim-cnc-01"),
            manager.start_device("sim-comp-01"),
        )
        assert all(v.runtime.running for v in views)
        await asyncio.sleep(0.15)
        assert http_hits >= 1
        assert len(recorder.clients) >= 1

        # Hot-switch running HTTP device to MQTT -> must cancel old task, close HTTP client, and publish MQTT
        old_task = manager._devices["sim-cnc-01"].task
        switched = await manager.update_device("sim-cnc-01", DeviceUpdateRequest(protocol="mqtt"))
        assert switched.protocol == "mqtt"
        assert switched.runtime.running is True
        assert old_task is not None and old_task.done()
        await asyncio.sleep(0.15)
        assert any(c.client_id == "sim-cnc-01" and len(c.published) >= 1 for c in recorder.clients)

        # Delete a running device -> cleanly cancels task and closes MQTT client
        running_task = manager._devices["sim-cnc-01"].task
        await manager.delete_device("sim-cnc-01")
        assert running_task is not None and running_task.done()
        cnc_clients = [c for c in recorder.clients if c.client_id == "sim-cnc-01"]
        assert all(not c.connected and not c.loop_running for c in cnc_clients)

        # Shutdown stops remaining running devices and closes all clients
        await manager.shutdown()
        assert all(not e.runtime.running for e in manager._devices.values())
        assert all(e.task is None or e.task.done() for e in manager._devices.values())
        assert all(not c.connected and not c.loop_running for c in recorder.clients)

    asyncio.run(_run())


def test_api_headers_static_ui_and_batch_controls(tmp_path: Path) -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "health_score": 94.0, "device_status": "running"})

    recorder = FakeMqttRecorder()
    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    app = create_app(
        settings,
        http_transport_override=httpx.MockTransport(_handler),
        mqtt_client_factory=recorder,
    )

    with TestClient(app) as client:
        # Static Studio UI served cleanly
        html = client.get("/")
        assert html.status_code == 200
        assert "Industrial Device Simulator Studio" in html.text
        assert client.get("/static/styles.css").status_code == 200
        assert client.get("/static/app.js").status_code == 200

        # Health & meta & Cache-Control: no-store
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.headers.get("cache-control") == "no-store"

        meta = client.get("/api/meta")
        assert meta.status_code == 200
        assert len(meta.json()["fault_modes"]) == 10

        # 404 FleetError also carries Cache-Control: no-store
        missing = client.get("/api/devices/does-not-exist")
        assert missing.status_code == 404
        assert missing.headers.get("cache-control") == "no-store"

        # Batch start-all & stop-all
        start_all = client.post("/api/fleet/start-all")
        assert start_all.status_code == 200
        assert start_all.json()["affected"] == 5

        stop_all = client.post("/api/fleet/stop-all")
        assert stop_all.status_code == 200
        assert stop_all.json()["summary"]["running_devices"] == 0

        # Clear logs
        cleared = client.delete("/api/logs")
        assert cleared.status_code == 200
        assert client.get("/api/logs").json()["total"] == 0


def test_cli_and_env_settings(monkeypatch) -> None:
    monkeypatch.setenv("SIM_HOST", "0.0.0.0")
    monkeypatch.setenv("SIM_PORT", "9095")
    monkeypatch.setenv("SIM_STATE_FILE", "data/custom_fleet.json")
    monkeypatch.setenv("SIM_TRUSTED_HOSTS", "sim.internal, studio.local")

    settings = SimulatorSettings.from_env()
    assert settings.host == "0.0.0.0"
    assert settings.port == 9095
    assert settings.state_file == Path("data/custom_fleet.json")
    assert settings.trusted_hosts == ("sim.internal", "studio.local")

    args = build_parser().parse_args(["--host", "127.0.0.1", "--port", "8099", "--state-file", "tmp.json"])
    override = SimulatorSettings.from_env(host=args.host, port=args.port, state_file=args.state_file)
    assert override.host == "127.0.0.1"
    assert override.port == 8099
    assert override.state_file == Path("tmp.json")


def test_csrf_and_dns_rebinding_protection(tmp_path: Path) -> None:
    settings = SimulatorSettings(host="127.0.0.1", state_file=tmp_path / "fleet.json")
    with TestClient(create_app(settings)) as client:
        # Modify a device name first so we can verify blocked reset-defaults doesn't touch state
        upd = client.patch("/api/devices/sim-cnc-01", json={"name": "Modified CNC"})
        assert upd.status_code == 200

        # Cross-site Origin on reset-defaults -> 403 + Cache-Control: no-store + state intact
        r_origin = client.post(
            "/api/fleet/reset-defaults",
            headers={"Origin": "https://evil.example"},
        )
        assert r_origin.status_code == 403
        assert r_origin.headers.get("cache-control") == "no-store"
        assert client.get("/api/devices/sim-cnc-01").json()["name"] == "Modified CNC"

        # Sec-Fetch-Site: cross-site on start-all -> 403 + Cache-Control: no-store + none started
        r_sfs = client.post(
            "/api/fleet/start-all",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_sfs.status_code == 403
        assert r_sfs.headers.get("cache-control") == "no-store"
        assert client.get("/api/devices").json()["summary"]["running_devices"] == 0

        # DNS Rebinding untrusted Host on loopback bind -> 403 + Cache-Control: no-store
        r_host = client.get("/api/devices", headers={"Host": "rebind.evil.example"})
        assert r_host.status_code == 403
        assert r_host.headers.get("cache-control") == "no-store"

        # Same-origin Origin & no-Origin requests succeed
        r_same = client.post(
            "/api/fleet/start-all",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        )
        assert r_same.status_code == 200
        r_no_origin = client.post("/api/fleet/stop-all")
        assert r_no_origin.status_code == 200


def test_concurrent_delete_aborts_waiting_send_once(tmp_path: Path) -> None:
    async def _run() -> None:
        from device_simulator.engine import FleetError

        sent_urls: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            sent_urls.append(str(request.url))
            return httpx.Response(200, json={"ok": True, "health_score": 95.0, "device_status": "running"})

        manager = FleetManager(
            tmp_path / "fleet.json",
            http_transport_override=httpx.MockTransport(_handler),
        )
        try:
            entry = manager._devices["sim-cnc-01"]
            # Hold entry.lock to deterministically race send_once against delete_device
            async with entry.lock:
                send_task = asyncio.create_task(manager.send_once("sim-cnc-01"))
                await asyncio.sleep(0.02)
                del_task = asyncio.create_task(manager.delete_device("sim-cnc-01"))
                await asyncio.sleep(0.02)

            deleted_id = await del_task
            assert deleted_id == "sim-cnc-01"
            try:
                await send_task
            except FleetError as exc:
                assert exc.status_code == 404
            else:
                raise AssertionError("send_once should have raised 404 for deleted device")
            assert sent_urls == []
        finally:
            await manager.shutdown()

    asyncio.run(_run())


def test_meta_exposes_device_type_profiles_for_ui(tmp_path: Path) -> None:
    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    with TestClient(create_app(settings)) as client:
        meta = client.get("/api/meta").json()
        profiles = meta["device_type_profiles"]
        assert "cnc_machine" in profiles
        assert "air_compressor" in profiles
        assert profiles["air_compressor"]["temp_threshold"] == 90.0
        assert any(m["key"] == "air_pressure" for m in profiles["air_compressor"]["extra_metrics"])
