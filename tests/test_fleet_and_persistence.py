"""Tests for fleet CRUD, Quick Pair parser, persistence recovery, and secret protection."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from device_simulator.app import create_app
from device_simulator.config import SimulatorSettings
from device_simulator.quick_pair import parse_quick_pair_text


def test_quick_pair_all_ind_ops_mas_formats() -> None:
    # 1. JSON from DeviceConnectionResponse
    conn_json = json.dumps(
        {
            "device_id": "cnc-shop-02",
            "line_id": "line-c",
            "protocol": "http",
            "http_ingest_url": "https://mas.aisort.cc.cd/api/ingest/http/cnc-shop-02",
            "ingest_token": "devtok_super_secret_123456",
            "mqtt_host": "10.0.0.8",
            "mqtt_port": 1883,
            "mqtt_topic": "factory/line-c/cnc-shop-02/telemetry",
        }
    )
    res_json = parse_quick_pair_text(conn_json)
    assert res_json.detected_format == "json"
    assert res_json.protocol == "http"
    assert res_json.device_id == "cnc-shop-02"
    assert res_json.line_id == "line-c"
    assert res_json.http_ingest_url == "https://mas.aisort.cc.cd/api/ingest/http/cnc-shop-02"
    assert res_json.http_token == "devtok_super_secret_123456"
    assert res_json.mqtt_broker_host == "10.0.0.8"
    assert res_json.mqtt_broker_port == 1883
    assert res_json.mqtt_topic == "factory/line-c/cnc-shop-02/telemetry"

    # 2. curl snippet copied from ind-ops-mas AssetIngestView
    curl_snippet = (
        "curl -X POST 'http://127.0.0.1:8000/api/ingest/http/pump-09' "
        "-H 'Content-Type: application/json' "
        "-H 'X-Device-Token: devtok_abc987654' "
        "-d '{\"temperature\": 68.5}'"
    )
    res_curl = parse_quick_pair_text(curl_snippet)
    assert res_curl.detected_format == "curl"
    assert res_curl.protocol == "http"
    assert res_curl.device_id == "pump-09"
    assert res_curl.http_ingest_url == "http://127.0.0.1:8000/api/ingest/http/pump-09"
    assert res_curl.http_token == "devtok_abc987654"

    # 3. mosquitto_pub snippet copied from ind-ops-mas
    mq_snippet = (
        "mosquitto_pub -h '127.0.0.1' -p 1884 "
        "-t 'factory/line-b/device/comp-07/telemetry' -u edge -P secretpw "
        "-m '{\"temperature\": 70}'"
    )
    res_mq = parse_quick_pair_text(mq_snippet)
    assert res_mq.detected_format == "mosquitto_pub"
    assert res_mq.protocol == "mqtt"
    assert res_mq.mqtt_broker_host == "127.0.0.1"
    assert res_mq.mqtt_broker_port == 1884
    assert res_mq.mqtt_topic == "factory/line-b/device/comp-07/telemetry"
    assert res_mq.line_id == "line-b"
    assert res_mq.device_id == "comp-07"
    assert res_mq.mqtt_username == "edge"
    assert res_mq.mqtt_password == "secretpw"

    # 4. Python HTTP example snippet
    py_snippet = """
import urllib.request
url = "http://127.0.0.1:8000/api/ingest/http/motor-05"
req = urllib.request.Request(url, headers={'X-Device-Token': "devtok_py_999"})
"""
    res_py = parse_quick_pair_text(py_snippet)
    assert res_py.detected_format == "python_http"
    assert res_py.device_id == "motor-05"
    assert res_py.http_token == "devtok_py_999"

    # 5. mqtt:// & mqtts:// URI (including TLS flag & malformed port resilience)
    res_uri = parse_quick_pair_text(
        "mqtts://user1:pass1@broker.local:8883/factory/line-a/sensor-01/telemetry"
    )
    assert res_uri.protocol == "mqtt"
    assert res_uri.mqtt_broker_host == "broker.local"
    assert res_uri.mqtt_broker_port == 8883
    assert res_uri.mqtt_use_tls is True
    assert "mqtt_use_tls" in res_uri.fields_found
    assert res_uri.mqtt_username == "user1"
    assert res_uri.mqtt_password == "pass1"
    assert res_uri.device_id == "sensor-01"
    assert res_uri.line_id == "line-a"

    res_bad_port = parse_quick_pair_text(
        "mqtt://broker.local:99999/factory/line-a/sensor-02/telemetry"
    )
    assert res_bad_port.protocol == "mqtt"
    assert res_bad_port.mqtt_broker_host == "broker.local"
    assert res_bad_port.mqtt_broker_port == 1883  # falls back safely after warning
    assert any("端口" in w for w in res_bad_port.warnings)


def test_fleet_crud_persistence_restart_and_secret_protection(tmp_path: Path) -> None:
    state_file = tmp_path / "fleet.json"
    settings = SimulatorSettings(state_file=state_file)
    secret_token = "devtok_DO_NOT_LEAK_889900"
    secret_mqtt_pw = "mqtt_pw_DO_NOT_LEAK_7766"

    with TestClient(create_app(settings)) as client:
        # Initial 5 presets all stopped
        resp = client.get("/api/devices")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body["summary"]["total_devices"] == 5
        assert body["summary"]["running_devices"] == 0
        assert all(not d["runtime"]["running"] for d in body["devices"])

        # Create custom device with secrets
        create_resp = client.post(
            "/api/devices",
            json={
                "device_id": "custom-press-02",
                "name": "自定义液压机 02",
                "line_id": "line-c",
                "device_type": "hydraulic_pump",
                "protocol": "http",
                "http_ingest_url": "http://127.0.0.1:8000/api/ingest/http/custom-press-02",
                "http_token": secret_token,
                "http_headers": {
                    "X-Custom-Edge": "edge-01",
                    "Authorization": "Bearer raw_hdr_secret",
                    "X-Custom-Token": "custom_tok_secret_999",
                    "Cookie": "sid=cookie_secret_val",
                },
                "mqtt_password": secret_mqtt_pw,
            },
        )
        assert create_resp.status_code == 201
        created = create_resp.json()
        assert created["http"]["has_http_token"] is True
        assert created["http"]["http_token_masked"] != ""
        assert created["mqtt"]["has_mqtt_password"] is True
        assert secret_token not in create_resp.text
        assert secret_mqtt_pw not in create_resp.text
        assert "raw_hdr_secret" not in create_resp.text
        assert "custom_tok_secret_999" not in create_resp.text
        assert "cookie_secret_val" not in create_resp.text
        assert created["http"]["headers"]["X-Custom-Edge"] == "edge-01"
        assert "••••" in created["http"]["headers"]["X-Custom-Token"]
        assert "••••" in created["http"]["headers"]["Authorization"]

        # PATCH with empty/omitted credentials MUST preserve existing secrets
        patch_keep = client.patch(
            "/api/devices/custom-press-02",
            json={
                "name": "自定义液压机 02（已更名）",
                "http_token": "",
                "mqtt_password": "",
            },
        )
        assert patch_keep.status_code == 200
        kept = patch_keep.json()
        assert kept["name"] == "自定义液压机 02（已更名）"
        assert kept["http"]["has_http_token"] is True
        assert kept["mqtt"]["has_mqtt_password"] is True
        assert secret_token not in patch_keep.text
        assert secret_mqtt_pw not in patch_keep.text

        # Export templates MUST strip all tokens, passwords, and sensitive headers
        export_resp = client.get("/api/fleet/export")
        assert export_resp.status_code == 200
        assert export_resp.json()["sanitized"] is True
        assert secret_token not in export_resp.text
        assert secret_mqtt_pw not in export_resp.text
        assert "raw_hdr_secret" not in export_resp.text
        assert "custom_tok_secret_999" not in export_resp.text
        assert "cookie_secret_val" not in export_resp.text

        # Logs MUST NEVER contain plaintext secrets
        logs_resp = client.get("/api/logs")
        assert secret_token not in logs_resp.text
        assert secret_mqtt_pw not in logs_resp.text

        # Clone clears credentials AND all sensitive HTTP headers for safety
        clone_resp = client.post("/api/devices/custom-press-02/clone", json={})
        assert clone_resp.status_code == 201
        cloned = clone_resp.json()
        assert cloned["http"]["has_http_token"] is False
        assert cloned["mqtt"]["has_mqtt_password"] is False
        assert cloned["http"]["headers"] == {"X-Custom-Edge": "edge-01"}

    # Simulate full server restart from persisted JSON file
    with TestClient(create_app(settings)) as client2:
        get_resp = client2.get("/api/devices/custom-press-02")
        assert get_resp.status_code == 200
        restored = get_resp.json()
        assert restored["name"] == "自定义液压机 02（已更名）"
        assert restored["http"]["has_http_token"] is True
        assert restored["mqtt"]["has_mqtt_password"] is True
        assert secret_token not in get_resp.text

        # Explicit clear flags remove secrets
        clear_resp = client2.patch(
            "/api/devices/custom-press-02",
            json={"clear_http_token": True, "clear_mqtt_password": True},
        )
        assert clear_resp.status_code == 200
        cleared = clear_resp.json()
        assert cleared["http"]["has_http_token"] is False
        assert cleared["http"]["http_token_masked"] == ""
        assert cleared["mqtt"]["has_mqtt_password"] is False

        # Delete & reset defaults
        del_resp = client2.delete("/api/devices/custom-press-02")
        assert del_resp.status_code == 200
        assert client2.get("/api/devices/custom-press-02").status_code == 404

        reset_resp = client2.post("/api/fleet/reset-defaults")
        assert reset_resp.status_code == 200
        assert reset_resp.json()["summary"]["total_devices"] == 5

        # Import templates (merge & replace)
        exported = client2.get("/api/fleet/export").json()["devices"][:2]
        exported[0]["id"] = "imported-dev-01"
        exported[0]["device_id"] = "imported-dev-01"
        imp_resp = client2.post(
            "/api/fleet/import",
            json={"mode": "replace", "devices": exported},
        )
        assert imp_resp.status_code == 200
        assert imp_resp.json()["imported"] == 2
        assert imp_resp.json()["summary"]["total_devices"] == 2
