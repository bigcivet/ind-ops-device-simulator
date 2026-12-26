"""Tests for MQTT transport alignment with ind-ops-mas, QoS/TLS/auth, reconnect, offline & packet_loss."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from device_simulator.app import create_app
from device_simulator.config import SimulatorSettings
from device_simulator.models import validate_mqtt_topic
from tests.conftest import FakeMqttRecorder


def test_mqtt_topic_validation_blocks_wildcards() -> None:
    assert validate_mqtt_topic("factory/line-a/cnc-01/telemetry") == "factory/line-a/cnc-01/telemetry"
    assert (
        validate_mqtt_topic("factory/line-a/device/cnc-01/telemetry")
        == "factory/line-a/device/cnc-01/telemetry"
    )
    with pytest.raises(ValueError):
        validate_mqtt_topic("factory/+/cnc-01/telemetry")
    with pytest.raises(ValueError):
        validate_mqtt_topic("factory/#")


def test_mqtt_publish_aligns_with_ind_ops_mas_telemetry_payload(tmp_path: Path) -> None:
    recorder = FakeMqttRecorder()
    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    app = create_app(settings, mqtt_client_factory=recorder, seed=42)

    with TestClient(app) as client:
        # Configure preset MQTT compressor with QoS=2, retain=True, TLS, auth
        upd = client.patch(
            "/api/devices/sim-comp-01",
            json={
                "mqtt_broker_host": "broker.internal",
                "mqtt_broker_port": 8883,
                "mqtt_topic": "factory/line-b/device/sim-comp-01/telemetry",
                "mqtt_qos": 2,
                "mqtt_retain": True,
                "mqtt_use_tls": True,
                "mqtt_tls_insecure": True,
                "mqtt_username": "edge-sim",
                "mqtt_password": "secret-mqtt-password",
            },
        )
        assert upd.status_code == 200
        assert "secret-mqtt-password" not in upd.text

        res = client.post("/api/devices/sim-comp-01/send-once")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["outcome"] == "sent"
        assert "secret-mqtt-password" not in res.text

        assert len(recorder.clients) == 1
        fake = recorder.clients[0]
        assert fake.connect_calls == [("broker.internal", 8883, 30)]
        assert fake.auth == ("edge-sim", "secret-mqtt-password")
        assert fake.tls_context is not None
        assert fake.disconnected_count >= 1  # transient send-once closes cleanly when stopped
        assert len(fake.published) == 1

        pub = fake.published[0]
        assert pub["topic"] == "factory/line-b/device/sim-comp-01/telemetry"
        assert pub["qos"] == 2
        assert pub["retain"] is True

        payload = json.loads(pub["payload"])
        # Strict ind-ops-mas TelemetryPayload schema (extra="forbid" keys exact set)
        expected_keys = {
            "device_id",
            "line_id",
            "ts",
            "temperature",
            "vibration",
            "current",
            "rpm",
            "health_score",
            "is_anomaly",
            "extra",
        }
        assert set(payload.keys()) == expected_keys
        assert payload["device_id"] == "sim-comp-01"
        assert payload["line_id"] == "line-b"
        assert payload["ts"].endswith("Z")
        assert 0.0 <= payload["health_score"] <= 100.0
        assert isinstance(payload["is_anomaly"], bool)
        assert {"air_pressure", "oil_temp", "noise", "load_rate"} <= set(payload["extra"].keys())


def test_mqtt_reconnect_offline_and_packet_loss(tmp_path: Path) -> None:
    recorder = FakeMqttRecorder(fail_first_publish=True)
    settings = SimulatorSettings(state_file=tmp_path / "fleet.json")
    app = create_app(settings, mqtt_client_factory=recorder, seed=7)

    with TestClient(app) as client:
        # First publish hits transient error and reconnects cleanly
        res = client.post("/api/devices/sim-comp-01/send-once")
        assert res.status_code == 200
        assert res.json()["ok"] is True
        assert len(recorder.clients) == 2  # initial + reconnect client
        assert len(recorder.clients[-1].published) == 1

        # Offline fault pauses publishing and disconnects
        fault_off = client.post("/api/devices/sim-comp-01/fault", json={"mode": "offline"})
        assert fault_off.status_code == 200
        off_res = client.post("/api/devices/sim-comp-01/send-once")
        assert off_res.json()["outcome"] == "offline"
        assert len(recorder.clients[-1].published) == 1  # unchanged

        # Packet loss drops frames without publishing
        client.post(
            "/api/devices/sim-comp-01/fault",
            json={"mode": "packet_loss", "packet_loss_rate": 0.95},
        )
        dropped_seen = 0
        for _ in range(10):
            r = client.post("/api/devices/sim-comp-01/send-once").json()
            if r["outcome"] == "dropped":
                dropped_seen += 1
        assert dropped_seen >= 6
