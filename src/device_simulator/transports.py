"""Async HTTP and MQTT device telemetry transports with strict security & clean lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from device_simulator.models import (
    HttpTransportConfig,
    MqttTransportConfig,
    validate_http_url,
    validate_mqtt_topic,
)


def redact_secrets(text: str, secrets: tuple[str, ...]) -> str:
    """Ensure secret values never leak into logs, summaries, or error messages."""
    redacted = text
    for secret in secrets:
        if secret and len(secret) >= 3:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


@dataclass(frozen=True)
class TransportResult:
    """Normalized outcome of sending a single telemetry frame."""

    ok: bool
    status_code: int | None
    latency_ms: float
    summary: str
    error: str | None = None


class HttpDeviceTransport:
    """Async HTTP POST telemetry transport enforcing http(s)-only and no redirect following."""

    def __init__(
        self,
        config: HttpTransportConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(config.timeout_seconds),
            transport=transport,
        )
        self._closed = False

    async def send(self, payload: dict[str, Any]) -> TransportResult:
        """POST JSON telemetry payload to the configured endpoint without following redirects."""
        url = validate_http_url(self._config.ingest_url, allow_empty=False)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        for k, v in self._config.headers.items():
            headers[k] = v
        if self._config.token:
            headers["X-Device-Token"] = self._config.token

        secrets = (self._config.token,)
        t0 = time.perf_counter()
        try:
            resp = await self._client.post(url, json=payload, headers=headers)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            return TransportResult(
                ok=False,
                status_code=None,
                latency_ms=latency_ms,
                summary=f"HTTP 请求异常 ({latency_ms:.1f} ms): {safe_err[:180]}",
                error=safe_err[:300],
            )

        status = int(resp.status_code)
        if 300 <= status < 400:
            msg = f"HTTP {status} 重定向已拦截（follow_redirects=False 防 Token 泄露）"
            return TransportResult(
                ok=False,
                status_code=status,
                latency_ms=latency_ms,
                summary=msg,
                error=msg,
            )

        body_preview = redact_secrets(resp.text.strip(), secrets)[:160]
        if 200 <= status < 300:
            summary = f"HTTP {status} OK ({latency_ms:.1f} ms)"
            try:
                parsed = resp.json()
                if isinstance(parsed, dict) and "health_score" in parsed:
                    alerts_new = len(parsed.get("alerts_created") or [])
                    summary = (
                        f"HTTP {status} OK · health={parsed.get('health_score')} · "
                        f"status={parsed.get('device_status', 'ok')}"
                        + (f" · 新告警+{alerts_new}" if alerts_new else "")
                        + f" ({latency_ms:.1f} ms)"
                    )
            except ValueError:
                pass
            return TransportResult(
                ok=True,
                status_code=status,
                latency_ms=latency_ms,
                summary=summary,
                error=None,
            )

        err_summary = f"HTTP {status} 失败 ({latency_ms:.1f} ms): {body_preview or 'No response body'}"
        return TransportResult(
            ok=False,
            status_code=status,
            latency_ms=latency_ms,
            summary=err_summary[:220],
            error=err_summary[:300],
        )

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self._client.aclose()


def _default_paho_client_factory(client_id: str) -> Any:
    import paho.mqtt.client as mqtt_client

    cb_ver = getattr(mqtt_client, "CallbackAPIVersion", None)
    if cb_ver is not None:
        version = getattr(cb_ver, "VERSION2", None) or getattr(cb_ver, "VERSION1", None)
        if version is not None:
            return mqtt_client.Client(callback_api_version=version, client_id=client_id)
    return mqtt_client.Client(client_id=client_id)


class MqttDeviceTransport:
    """Per-device MQTT 3.1.1 publisher with reconnect, QoS/retain, TLS, auth, and clean disconnect."""

    def __init__(
        self,
        config: MqttTransportConfig,
        *,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._config = config
        self._client_factory = client_factory or _default_paho_client_factory
        self._client: Any = None
        self._connected = False
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._connected

    def _connect_sync(self) -> None:
        self._disconnect_sync()
        client_id = self._config.client_id or "ind-ops-sim"
        client = self._client_factory(client_id)

        if self._config.username or self._config.password:
            client.username_pw_set(self._config.username, self._config.password)

        if self._config.use_tls:
            ctx = ssl.create_default_context()
            if self._config.tls_insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            client.tls_set_context(ctx)

        def _on_disconnect(*_args: Any, **_kwargs: Any) -> None:
            self._connected = False

        client.on_disconnect = _on_disconnect
        client.connect(
            self._config.broker_host,
            int(self._config.broker_port),
            keepalive=int(self._config.keepalive),
        )
        client.loop_start()
        self._client = client
        self._connected = True

    def _disconnect_sync(self) -> None:
        client = self._client
        self._client = None
        self._connected = False
        if client is None:
            return
        with contextlib.suppress(Exception):
            client.loop_stop()
        with contextlib.suppress(Exception):
            client.disconnect()

    def _publish_sync(self, topic: str, payload_json: str) -> None:
        if self._client is None or not self._connected:
            self._connect_sync()

        try:
            info = self._client.publish(
                topic,
                payload_json,
                qos=int(self._config.qos),
                retain=bool(self._config.retain),
            )
            rc = getattr(info, "rc", 0)
            if rc not in (0, None):
                raise ConnectionError(f"MQTT publish returned error code {rc}")
            wait_fn = getattr(info, "wait_for_publish", None)
            if callable(wait_fn):
                wait_fn(timeout=3.0)
        except Exception as first_exc:
            # One transparent reconnect attempt before surfacing error
            self._connect_sync()
            info = self._client.publish(
                topic,
                payload_json,
                qos=int(self._config.qos),
                retain=bool(self._config.retain),
            )
            rc = getattr(info, "rc", 0)
            if rc not in (0, None):
                raise ConnectionError(
                    f"MQTT publish failed after reconnect (rc={rc})"
                ) from first_exc
            wait_fn = getattr(info, "wait_for_publish", None)
            if callable(wait_fn):
                wait_fn(timeout=3.0)

    async def send(self, payload: dict[str, Any]) -> TransportResult:
        """Publish a JSON telemetry message to the configured MQTT broker & topic."""
        topic = validate_mqtt_topic(self._config.topic, allow_empty=False)
        payload_json = json.dumps(payload, ensure_ascii=False)
        secrets = (self._config.password,)

        async with self._lock:
            t0 = time.perf_counter()
            try:
                await asyncio.to_thread(self._publish_sync, topic, payload_json)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return TransportResult(
                    ok=True,
                    status_code=None,
                    latency_ms=latency_ms,
                    summary=(
                        f"MQTT PUB {self._config.broker_host}:{self._config.broker_port} "
                        f"[{topic}] QoS={self._config.qos} ({latency_ms:.1f} ms)"
                    ),
                    error=None,
                )
            except Exception as exc:  # noqa: BLE001
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self._connected = False
                safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
                return TransportResult(
                    ok=False,
                    status_code=None,
                    latency_ms=latency_ms,
                    summary=f"MQTT 发布失败 ({latency_ms:.1f} ms): {safe_err[:180]}",
                    error=safe_err[:300],
                )

    async def aclose(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._disconnect_sync)


__all__ = [
    "HttpDeviceTransport",
    "MqttDeviceTransport",
    "TransportResult",
    "redact_secrets",
]
