"""Async HTTP and MQTT device telemetry transports with strict security & clean lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final

import httpx

from device_simulator.models import (
    HttpTransportConfig,
    MqttTransportConfig,
    is_sensitive_header_name,
    validate_http_url,
    validate_mqtt_topic,
)

MAX_HTTP_RESPONSE_BYTES: Final[int] = 65_536
MQTT_CONNECT_TIMEOUT_SECONDS: Final[float] = 5.0
MQTT_PUBLISH_TIMEOUT_SECONDS: Final[float] = 3.0


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    """Ensure secret values never leak into logs, summaries, or error messages."""
    redacted = text
    # Sort longest first so full headers like 'Bearer secret' redact before sub-tokens
    candidates = sorted({s for s in secrets if s and len(s) >= 3}, key=len, reverse=True)
    for secret in candidates:
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _collect_http_secrets(config: HttpTransportConfig) -> list[str]:
    secrets: list[str] = []
    if config.token:
        secrets.append(config.token)
    for k, v in config.headers.items():
        if not v or not is_sensitive_header_name(k):
            continue
        secrets.append(v)
        parts = v.split()
        if len(parts) >= 2 and len(parts[-1]) >= 3:
            secrets.append(parts[-1])
    return secrets


def _reason_code_is_success(rc: Any) -> bool:
    """Return True for paho-mqtt v1 integer 0 or paho-mqtt v2 ReasonCode Success."""
    if rc is None:
        return True
    if isinstance(rc, bool):
        return False
    if isinstance(rc, int):
        return rc == 0
    if hasattr(rc, "is_failure"):
        return not bool(rc.is_failure)
    if hasattr(rc, "value"):
        return rc.value == 0
    return rc == 0


@dataclass(frozen=True)
class TransportResult:
    """Normalized outcome of sending a single telemetry frame."""

    ok: bool
    status_code: int | None
    latency_ms: float
    summary: str
    error: str | None = None


class HttpDeviceTransport:
    """Async HTTP POST telemetry transport enforcing http(s)-only, bounded stream, and no redirects."""

    def __init__(
        self,
        config: HttpTransportConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_response_bytes: int = MAX_HTTP_RESPONSE_BYTES,
    ) -> None:
        self._config = config
        self._max_response_bytes = max(1024, int(max_response_bytes))
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(config.timeout_seconds),
            transport=transport,
        )
        self._closed = False

    def _build_request_headers(self) -> dict[str, str]:
        """Deduplicate headers case-insensitively and ensure X-Device-Token is authoritative."""
        headers_by_lower: dict[str, tuple[str, str]] = {
            "content-type": ("Content-Type", "application/json"),
        }
        for key, val in self._config.headers.items():
            headers_by_lower[key.lower()] = (key, val)
        if self._config.token:
            headers_by_lower["x-device-token"] = ("X-Device-Token", self._config.token)
        return {orig_k: val for orig_k, val in headers_by_lower.values()}

    async def send(self, payload: dict[str, Any]) -> TransportResult:
        """POST JSON telemetry payload without redirects and with bounded response reading."""
        url = validate_http_url(self._config.ingest_url, allow_empty=False)
        headers = self._build_request_headers()
        secrets = _collect_http_secrets(self._config)

        t0 = time.perf_counter()
        try:
            async with self._client.stream("POST", url, json=payload, headers=headers) as resp:
                status = int(resp.status_code)
                if 300 <= status < 400:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    msg = f"HTTP {status} 重定向已拦截（follow_redirects=False 防 Token 泄露）"
                    return TransportResult(
                        ok=False,
                        status_code=status,
                        latency_ms=latency_ms,
                        summary=msg,
                        error=msg,
                    )

                chunks: list[bytes] = []
                total_bytes = 0
                truncated = False
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    remaining = self._max_response_bytes - total_bytes
                    if remaining <= 0:
                        truncated = True
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        total_bytes += remaining
                        truncated = True
                        break
                    chunks.append(chunk)
                    total_bytes += len(chunk)

                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                raw_text = b"".join(chunks).decode("utf-8", errors="replace")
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

        body_preview = redact_secrets(raw_text.strip(), secrets)[:160]
        if truncated and body_preview:
            body_preview = f"{body_preview} [truncated]"

        if 200 <= status < 300:
            summary = f"HTTP {status} OK ({latency_ms:.1f} ms)"
            if not truncated and raw_text.strip():
                try:
                    parsed = json.loads(raw_text)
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
            elif truncated:
                summary = f"HTTP {status} OK (响应体超过 64 KiB 已截断, {latency_ms:.1f} ms)"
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
    """Per-device MQTT 3.1.1 publisher with CONNACK verification, publish ack check, and safe disconnect."""

    def __init__(
        self,
        config: MqttTransportConfig,
        *,
        client_factory: Callable[[str], Any] | None = None,
        connect_timeout: float = MQTT_CONNECT_TIMEOUT_SECONDS,
        publish_timeout: float = MQTT_PUBLISH_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._client_factory = client_factory or _default_paho_client_factory
        self._connect_timeout = max(0.2, float(connect_timeout))
        self._publish_timeout = max(0.2, float(publish_timeout))
        self._client: Any = None
        self._connected = False
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._connected

    @staticmethod
    def _cleanup_client_sync(client: Any) -> None:
        """Send DISCONNECT before stopping network loop so broker receives clean disconnect frame."""
        if client is None:
            return
        with contextlib.suppress(Exception):
            client.disconnect()
        with contextlib.suppress(Exception):
            client.loop_stop()

    def _disconnect_sync(self) -> None:
        client = self._client
        self._client = None
        self._connected = False
        self._cleanup_client_sync(client)

    def _connect_sync(self) -> None:
        self._disconnect_sync()
        client_id = self._config.client_id or "ind-ops-sim"
        client = self._client_factory(client_id)

        if hasattr(client, "connect_timeout"):
            with contextlib.suppress(Exception):
                client.connect_timeout = self._connect_timeout

        if self._config.username or self._config.password:
            client.username_pw_set(self._config.username, self._config.password)

        if self._config.use_tls:
            ctx = ssl.create_default_context()
            if self._config.tls_insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            client.tls_set_context(ctx)

        connect_event = threading.Event()
        connect_state: dict[str, Any] = {"rc": None}

        def _on_connect(*args: Any, **_kwargs: Any) -> None:
            # paho v1: (client, userdata, flags, rc) -> args[3]
            # paho v2: (client, userdata, flags, reason_code, properties) -> args[3]
            rc = args[3] if len(args) >= 4 else 0
            connect_state["rc"] = rc
            connect_event.set()

        def _on_disconnect(*_args: Any, **_kwargs: Any) -> None:
            self._connected = False

        client.on_connect = _on_connect
        client.on_disconnect = _on_disconnect

        try:
            connect_rc = client.connect(
                self._config.broker_host,
                int(self._config.broker_port),
                keepalive=int(self._config.keepalive),
            )
            if connect_rc is not None and not _reason_code_is_success(connect_rc):
                raise ConnectionError(f"MQTT connect failed with code {connect_rc}")

            client.loop_start()
            if not connect_event.wait(timeout=self._connect_timeout):
                raise TimeoutError(
                    f"MQTT CONNACK timeout after {self._connect_timeout:.1f}s "
                    f"({self._config.broker_host}:{self._config.broker_port})"
                )
            if not _reason_code_is_success(connect_state["rc"]):
                raise ConnectionError(
                    f"MQTT broker rejected connection (CONNACK={connect_state['rc']})"
                )
            self._client = client
            self._connected = True
        except Exception:
            self._cleanup_client_sync(client)
            self._client = None
            self._connected = False
            raise

    def _publish_once_sync(self, topic: str, payload_json: str) -> None:
        if self._client is None or not self._connected:
            self._connect_sync()

        info = self._client.publish(
            topic,
            payload_json,
            qos=int(self._config.qos),
            retain=bool(self._config.retain),
        )
        rc = getattr(info, "rc", 0)
        if not _reason_code_is_success(rc):
            self._connected = False
            raise ConnectionError(f"MQTT publish returned error code {rc}")

        wait_fn = getattr(info, "wait_for_publish", None)
        if callable(wait_fn):
            wait_fn(timeout=self._publish_timeout)

        is_published_fn = getattr(info, "is_published", None)
        if callable(is_published_fn) and not bool(is_published_fn()):
            self._connected = False
            raise TimeoutError(
                f"MQTT publish acknowledgement timed out (is_published=False, QoS={self._config.qos})"
            )

    def _publish_sync(self, topic: str, payload_json: str) -> None:
        try:
            self._publish_once_sync(topic, payload_json)
        except Exception as first_exc:
            # One transparent reconnect + retry before surfacing failure
            try:
                self._connect_sync()
                self._publish_once_sync(topic, payload_json)
            except Exception as retry_exc:
                self._disconnect_sync()
                raise retry_exc from first_exc

    async def send_to_topic(self, topic: str, payload: dict[str, Any]) -> TransportResult:
        """Publish a JSON message to an explicit MQTT topic."""
        valid_topic = validate_mqtt_topic(topic, allow_empty=False)
        payload_json = json.dumps(payload, ensure_ascii=False)
        secrets = (self._config.password,)

        async with self._lock:
            t0 = time.perf_counter()
            try:
                await asyncio.to_thread(self._publish_sync, valid_topic, payload_json)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return TransportResult(
                    ok=True,
                    status_code=None,
                    latency_ms=latency_ms,
                    summary=(
                        f"MQTT PUB {self._config.broker_host}:{self._config.broker_port} "
                        f"[{valid_topic}] QoS={self._config.qos} ({latency_ms:.1f} ms)"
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

    async def send(self, payload: dict[str, Any]) -> TransportResult:
        """Publish a JSON telemetry message to the configured MQTT telemetry topic."""
        return await self.send_to_topic(self._config.topic, payload)

    async def aclose(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._disconnect_sync)


__all__ = [
    "MAX_HTTP_RESPONSE_BYTES",
    "MQTT_CONNECT_TIMEOUT_SECONDS",
    "MQTT_PUBLISH_TIMEOUT_SECONDS",
    "HttpDeviceTransport",
    "MqttDeviceTransport",
    "TransportResult",
    "redact_secrets",
]
