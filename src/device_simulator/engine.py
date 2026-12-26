"""Async fleet manager orchestrating simulated HTTP/MQTT devices, faults, logs, and lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from device_simulator.config import DEFAULT_LOG_CAPACITY
from device_simulator.generator import DeviceTelemetryGenerator
from device_simulator.models import (
    CloneDeviceRequest,
    DeviceConfig,
    DeviceCreateRequest,
    DevicePublicView,
    DeviceRuntimeSnapshot,
    DeviceUpdateRequest,
    FaultConfig,
    FaultMode,
    FaultUpdateRequest,
    FleetImportRequest,
    FleetSummary,
    HttpTransportConfig,
    LogEntry,
    LogLevel,
    MqttTransportConfig,
    SendOnceResponse,
    default_mqtt_topic,
    utc_now,
)
from device_simulator.persistence import FleetPersistence
from device_simulator.presets import build_default_fleet, default_profile_for_device_type
from device_simulator.transports import HttpDeviceTransport, MqttDeviceTransport

logger = logging.getLogger(__name__)


class FleetError(Exception):
    """Domain error mapped cleanly to HTTP status codes in FastAPI."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass
class _ManagedDevice:
    config: DeviceConfig
    generator: DeviceTelemetryGenerator = field(default_factory=DeviceTelemetryGenerator)
    runtime: DeviceRuntimeSnapshot = field(default_factory=DeviceRuntimeSnapshot)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    http_transport: HttpDeviceTransport | None = None
    mqtt_transport: MqttDeviceTransport | None = None
    offline_logged: bool = False


class FleetManager:
    """Central coordinator managing device configs, async worker tasks, transports, and logs."""

    def __init__(
        self,
        state_file: Path,
        *,
        log_capacity: int = DEFAULT_LOG_CAPACITY,
        http_transport_override: httpx.AsyncBaseTransport | None = None,
        mqtt_client_factory: Callable[[str], Any] | None = None,
        seed: int | None = None,
    ) -> None:
        self._persistence = FleetPersistence(state_file)
        self._http_transport_override = http_transport_override
        self._mqtt_client_factory = mqtt_client_factory
        self._seed = seed

        self._devices: dict[str, _ManagedDevice] = {}
        self._logs: deque[LogEntry] = deque(maxlen=max(50, log_capacity))
        self._log_seq = 0
        self._fleet_lock = asyncio.Lock()

        self._load_initial_fleet()

    def _new_generator(self) -> DeviceTelemetryGenerator:
        return DeviceTelemetryGenerator(seed=self._seed)

    def _load_initial_fleet(self) -> None:
        loaded = self._persistence.load()
        configs = loaded if loaded is not None else build_default_fleet()
        for cfg in configs:
            self._devices[cfg.id] = _ManagedDevice(
                config=cfg,
                generator=self._new_generator(),
            )
        if loaded is None:
            self._persistence.save(configs)

    def _save_state(self) -> None:
        self._persistence.save([entry.config for entry in self._devices.values()])

    def _append_log(
        self,
        *,
        config: DeviceConfig,
        level: LogLevel,
        event: str,
        summary: str,
        status_code: int | None = None,
        latency_ms: float | None = None,
        payload_preview: dict[str, Any] | None = None,
    ) -> LogEntry:
        self._log_seq += 1
        entry = LogEntry(
            seq=self._log_seq,
            ts=utc_now(),
            sim_id=config.id,
            device_id=config.device_id,
            device_name=config.name,
            protocol=config.protocol,
            level=level,
            event=event,
            status_code=status_code,
            latency_ms=latency_ms,
            summary=summary,
            payload_preview=copy.deepcopy(payload_preview) if payload_preview is not None else None,
        )
        self._logs.appendleft(entry)
        return entry

    def _get_entry(self, sim_id: str) -> _ManagedDevice:
        entry = self._devices.get(sim_id)
        if entry is None:
            raise FleetError(404, "NOT_FOUND", f"Simulated device '{sim_id}' not found.")
        return entry

    def _check_auto_recovery(self, entry: _ManagedDevice) -> bool:
        """Check if fault auto-recovery timer has expired and revert to normal if so."""
        fault = entry.config.fault
        if fault.mode == FaultMode.NORMAL or fault.recover_at is None:
            return False
        if utc_now() < fault.recover_at:
            return False

        prev_mode = fault.mode.value
        fault.mode = FaultMode.NORMAL
        fault.fault_started_at = None
        fault.recover_at = None
        fault.auto_recover_seconds = 0.0
        entry.generator.reset_fault_state()
        entry.offline_logged = False
        entry.config.updated_at = utc_now()
        if entry.runtime.running:
            entry.runtime.state = "running"
        self._append_log(
            config=entry.config,
            level="info",
            event="auto_recover",
            summary=f"故障模式 '{prev_mode}' 自动恢复定时到期，已恢复 normal 稳态运行",
        )
        self._save_state()
        return True

    def _refresh_runtime_state_label(self, entry: _ManagedDevice) -> None:
        if not entry.runtime.running:
            entry.runtime.state = "stopped"
        elif entry.config.fault.mode == FaultMode.OFFLINE:
            entry.runtime.state = "offline"
        elif entry.config.fault.mode != FaultMode.NORMAL or bool(entry.config.fault.metric_overrides):
            entry.runtime.state = "faulted"
        elif entry.runtime.last_error:
            entry.runtime.state = "error"
        else:
            entry.runtime.state = "running"

    def _to_public_view(self, entry: _ManagedDevice) -> DevicePublicView:
        self._check_auto_recovery(entry)
        entry.runtime.mqtt_connected = bool(
            entry.mqtt_transport is not None and entry.mqtt_transport.connected
        )
        self._refresh_runtime_state_label(entry)
        return DevicePublicView.from_config_and_runtime(entry.config, entry.runtime)

    def build_summary(self) -> FleetSummary:
        views = [self._to_public_view(e) for e in self._devices.values()]
        return FleetSummary(
            total_devices=len(views),
            running_devices=sum(1 for v in views if v.runtime.running),
            faulted_devices=sum(
                1
                for v in views
                if v.fault.mode != FaultMode.NORMAL or bool(v.fault.metric_overrides)
            ),
            offline_devices=sum(1 for v in views if v.fault.mode == FaultMode.OFFLINE),
            http_devices=sum(1 for v in views if v.protocol == "http"),
            mqtt_devices=sum(1 for v in views if v.protocol == "mqtt"),
            total_sent=sum(v.runtime.sent_count for v in views),
            total_failed=sum(v.runtime.failed_count for v in views),
            total_dropped=sum(v.runtime.dropped_count for v in views),
        )

    def list_devices(self) -> tuple[FleetSummary, list[DevicePublicView]]:
        views = [self._to_public_view(e) for e in self._devices.values()]
        summary = FleetSummary(
            total_devices=len(views),
            running_devices=sum(1 for v in views if v.runtime.running),
            faulted_devices=sum(
                1
                for v in views
                if v.fault.mode != FaultMode.NORMAL or bool(v.fault.metric_overrides)
            ),
            offline_devices=sum(1 for v in views if v.fault.mode == FaultMode.OFFLINE),
            http_devices=sum(1 for v in views if v.protocol == "http"),
            mqtt_devices=sum(1 for v in views if v.protocol == "mqtt"),
            total_sent=sum(v.runtime.sent_count for v in views),
            total_failed=sum(v.runtime.failed_count for v in views),
            total_dropped=sum(v.runtime.dropped_count for v in views),
        )
        return summary, views

    def get_device(self, sim_id: str) -> DevicePublicView:
        entry = self._get_entry(sim_id)
        return self._to_public_view(entry)

    async def _close_transports(self, entry: _ManagedDevice) -> None:
        if entry.http_transport is not None:
            t = entry.http_transport
            entry.http_transport = None
            await t.aclose()
        if entry.mqtt_transport is not None:
            m = entry.mqtt_transport
            entry.mqtt_transport = None
            await m.aclose()
        entry.runtime.mqtt_connected = False

    def _ensure_http_transport(self, entry: _ManagedDevice) -> HttpDeviceTransport:
        if entry.http_transport is None:
            entry.http_transport = HttpDeviceTransport(
                entry.config.http,
                transport=self._http_transport_override,
            )
        return entry.http_transport

    def _ensure_mqtt_transport(self, entry: _ManagedDevice) -> MqttDeviceTransport:
        if entry.mqtt_transport is None:
            entry.mqtt_transport = MqttDeviceTransport(
                entry.config.mqtt,
                client_factory=self._mqtt_client_factory,
            )
        return entry.mqtt_transport

    async def _stop_task_unlocked(self, entry: _ManagedDevice) -> None:
        task = entry.task
        entry.task = None
        entry.runtime.running = False
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._close_transports(entry)
        entry.offline_logged = False
        self._refresh_runtime_state_label(entry)

    async def _dispatch_frame_unlocked(self, entry: _ManagedDevice) -> SendOnceResponse:
        """Generate and transmit a single telemetry frame for ``entry`` (caller holds entry.lock)."""
        self._check_auto_recovery(entry)
        cfg = entry.config
        fault = cfg.fault

        # 1. Offline fault: disconnect MQTT and skip emitting frames
        if fault.mode == FaultMode.OFFLINE:
            if entry.mqtt_transport is not None:
                await entry.mqtt_transport.aclose()
                entry.mqtt_transport = None
            entry.runtime.mqtt_connected = False
            entry.runtime.state = "offline"
            msg = f"设备 {cfg.device_id} 处于离线断连故障态，已暂停遥测发送"
            entry.runtime.last_response_summary = msg
            if not entry.offline_logged:
                entry.offline_logged = True
                self._append_log(
                    config=cfg,
                    level="offline",
                    event="offline_pause",
                    summary=msg,
                )
            return SendOnceResponse(
                ok=True,
                outcome="offline",
                summary=msg,
                payload=None,
                device=self._to_public_view(entry),
            )

        entry.offline_logged = False
        frame = entry.generator.generate(cfg)
        entry.runtime.step_count += 1
        entry.runtime.latest_metrics = {
            "temperature": frame.temperature,
            "vibration": frame.vibration,
            "current": frame.current,
            "rpm": frame.rpm,
        }
        entry.runtime.latest_extra_metrics = dict(frame.extra)
        entry.runtime.latest_health_score = frame.health_score
        entry.runtime.latest_is_anomaly = frame.is_anomaly

        payload = frame.to_http_payload() if cfg.protocol == "http" else frame.to_mqtt_payload()
        entry.runtime.last_payload = copy.deepcopy(payload)

        # 2. Packet loss fault: probabilistically drop frame before transport
        if entry.generator.should_drop_packet(fault):
            entry.runtime.dropped_count += 1
            msg = (
                f"模拟丢包（rate={int(fault.packet_loss_rate * 100)}%）："
                f"已丢弃第 #{entry.runtime.step_count} 帧遥测"
            )
            entry.runtime.last_response_summary = msg
            self._append_log(
                config=cfg,
                level="dropped",
                event="packet_dropped",
                summary=msg,
                payload_preview=payload,
            )
            self._refresh_runtime_state_label(entry)
            return SendOnceResponse(
                ok=True,
                outcome="dropped",
                summary=msg,
                payload=payload,
                device=self._to_public_view(entry),
            )

        # 3. Actual transport send
        if cfg.protocol == "http":
            transport = self._ensure_http_transport(entry)
            result = await transport.send(payload)
        else:
            mqtt_transport = self._ensure_mqtt_transport(entry)
            result = await mqtt_transport.send(payload)
            entry.runtime.mqtt_connected = mqtt_transport.connected

        entry.runtime.last_latency_ms = result.latency_ms
        entry.runtime.last_status_code = result.status_code
        entry.runtime.last_response_summary = result.summary
        entry.runtime.last_sent_at = utc_now()

        if result.ok:
            entry.runtime.sent_count += 1
            entry.runtime.last_error = None
            level: LogLevel = "warn" if frame.is_anomaly else "ok"
            self._append_log(
                config=cfg,
                level=level,
                event="telemetry_sent",
                status_code=result.status_code,
                latency_ms=result.latency_ms,
                summary=result.summary,
                payload_preview=payload,
            )
            self._refresh_runtime_state_label(entry)
            return SendOnceResponse(
                ok=True,
                outcome="sent",
                status_code=result.status_code,
                latency_ms=result.latency_ms,
                summary=result.summary,
                payload=payload,
                device=self._to_public_view(entry),
            )

        entry.runtime.failed_count += 1
        entry.runtime.last_error = result.error or result.summary
        self._append_log(
            config=cfg,
            level="error",
            event="telemetry_error",
            status_code=result.status_code,
            latency_ms=result.latency_ms,
            summary=result.summary,
            payload_preview=payload,
        )
        self._refresh_runtime_state_label(entry)
        return SendOnceResponse(
            ok=False,
            outcome="error",
            status_code=result.status_code,
            latency_ms=result.latency_ms,
            summary=result.summary,
            payload=payload,
            device=self._to_public_view(entry),
        )

    async def _device_loop(self, sim_id: str) -> None:
        try:
            while True:
                entry = self._devices.get(sim_id)
                if entry is None:
                    return
                async with entry.lock:
                    if not entry.runtime.running:
                        return
                    interval = entry.config.interval_seconds
                    await self._dispatch_frame_unlocked(entry)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected error in simulator loop for %s: %s", sim_id, exc)
            entry = self._devices.get(sim_id)
            if entry is not None:
                entry.runtime.running = False
                entry.runtime.last_error = f"{type(exc).__name__}: {exc}"
                entry.runtime.state = "error"

    async def start_device(self, sim_id: str) -> DevicePublicView:
        entry = self._get_entry(sim_id)
        async with entry.lock:
            if entry.task is not None and not entry.task.done():
                return self._to_public_view(entry)
            entry.runtime.running = True
            entry.runtime.last_error = None
            entry.offline_logged = False
            self._refresh_runtime_state_label(entry)
            entry.task = asyncio.create_task(
                self._device_loop(sim_id),
                name=f"sim-device-{sim_id}",
            )
            self._append_log(
                config=entry.config,
                level="info",
                event="device_started",
                summary=(
                    f"已启动 {entry.config.protocol.upper()} 模拟设备 "
                    f"(间隔 {entry.config.interval_seconds}s)"
                ),
            )
            return self._to_public_view(entry)

    async def stop_device(self, sim_id: str) -> DevicePublicView:
        entry = self._get_entry(sim_id)
        async with entry.lock:
            was_running = entry.runtime.running or (entry.task is not None and not entry.task.done())
            await self._stop_task_unlocked(entry)
            if was_running:
                self._append_log(
                    config=entry.config,
                    level="info",
                    event="device_stopped",
                    summary="已停止模拟设备并释放传输连接",
                )
            return self._to_public_view(entry)

    async def send_once(self, sim_id: str) -> SendOnceResponse:
        entry = self._get_entry(sim_id)
        async with entry.lock:
            res = await self._dispatch_frame_unlocked(entry)
            # If device is not running continuously, close transient HTTP/MQTT transports cleanly
            if not entry.runtime.running:
                await self._close_transports(entry)
                res.device = self._to_public_view(entry)
            return res

    async def start_all(self) -> tuple[int, FleetSummary]:
        started = 0
        for sim_id in list(self._devices.keys()):
            entry = self._devices.get(sim_id)
            if entry is None:
                continue
            if not entry.runtime.running:
                await self.start_device(sim_id)
                started += 1
        return started, self.build_summary()

    async def stop_all(self) -> tuple[int, FleetSummary]:
        stopped = 0
        for sim_id in list(self._devices.keys()):
            entry = self._devices.get(sim_id)
            if entry is None:
                continue
            if entry.runtime.running or (entry.task is not None and not entry.task.done()):
                await self.stop_device(sim_id)
                stopped += 1
        return stopped, self.build_summary()

    async def create_device(self, req: DeviceCreateRequest) -> DevicePublicView:
        async with self._fleet_lock:
            sim_id = req.id or req.device_id
            if sim_id in self._devices:
                if req.id is not None:
                    raise FleetError(409, "CONFLICT", f"Device id '{sim_id}' already exists.")
                sim_id = f"{req.device_id[:55]}-{uuid4().hex[:6]}"

            profile = req.profile or default_profile_for_device_type(req.device_type)
            now = utc_now()
            ingest_url = req.http_ingest_url or f"http://127.0.0.1:8000/api/ingest/http/{req.device_id}"
            topic = req.mqtt_topic or default_mqtt_topic(req.line_id, req.device_id)
            client_id = req.mqtt_client_id or f"sim-{req.device_id}"

            try:
                cfg = DeviceConfig(
                    id=sim_id,
                    device_id=req.device_id,
                    name=req.name,
                    line_id=req.line_id,
                    device_type=req.device_type,
                    description=req.description,
                    protocol=req.protocol,
                    interval_seconds=req.interval_seconds,
                    http=HttpTransportConfig(
                        ingest_url=ingest_url,
                        token=req.http_token,
                        headers=req.http_headers,
                        timeout_seconds=req.http_timeout_seconds,
                    ),
                    mqtt=MqttTransportConfig(
                        broker_host=req.mqtt_broker_host,
                        broker_port=req.mqtt_broker_port,
                        topic=topic,
                        qos=req.mqtt_qos,
                        retain=req.mqtt_retain,
                        client_id=client_id,
                        use_tls=req.mqtt_use_tls,
                        tls_insecure=req.mqtt_tls_insecure,
                        username=req.mqtt_username,
                        password=req.mqtt_password,
                        keepalive=req.mqtt_keepalive,
                    ),
                    profile=profile,
                    fault=FaultConfig(),
                    created_at=now,
                    updated_at=now,
                )
            except ValueError as exc:
                raise FleetError(422, "VALIDATION_ERROR", str(exc)) from exc

            entry = _ManagedDevice(config=cfg, generator=self._new_generator())
            self._devices[sim_id] = entry
            self._save_state()
            self._append_log(
                config=cfg,
                level="info",
                event="device_created",
                summary=f"新增模拟设备 {cfg.name} ({cfg.device_id} · {cfg.protocol.upper()})",
            )
            return self._to_public_view(entry)

    async def update_device(self, sim_id: str, req: DeviceUpdateRequest) -> DevicePublicView:
        entry = self._get_entry(sim_id)
        async with entry.lock:
            was_running = entry.runtime.running
            old = entry.config
            fields_set = req.model_fields_set

            new_device_id = req.device_id if req.device_id is not None else old.device_id
            new_line_id = req.line_id if req.line_id is not None else old.line_id
            new_protocol = req.protocol if req.protocol is not None else old.protocol

            # Secret preservation rules
            if req.clear_http_token:
                new_http_token = ""
            elif req.http_token is not None and req.http_token != "":
                new_http_token = req.http_token
            else:
                new_http_token = old.http.token

            if req.clear_mqtt_password:
                new_mqtt_password = ""
            elif req.mqtt_password is not None and req.mqtt_password != "":
                new_mqtt_password = req.mqtt_password
            else:
                new_mqtt_password = old.mqtt.password

            # Keep default MQTT topic synced if device_id or line_id changed and topic wasn't explicitly set
            old_default_topic = default_mqtt_topic(old.line_id, old.device_id)
            if "mqtt_topic" in fields_set and req.mqtt_topic is not None:
                new_topic = req.mqtt_topic or default_mqtt_topic(new_line_id, new_device_id)
            elif old.mqtt.topic == old_default_topic:
                new_topic = default_mqtt_topic(new_line_id, new_device_id)
            else:
                new_topic = old.mqtt.topic

            old_default_client = f"sim-{old.device_id}"
            if "mqtt_client_id" in fields_set and req.mqtt_client_id is not None:
                new_client_id = req.mqtt_client_id or f"sim-{new_device_id}"
            elif old.mqtt.client_id == old_default_client:
                new_client_id = f"sim-{new_device_id}"
            else:
                new_client_id = old.mqtt.client_id

            new_http_url = (
                req.http_ingest_url
                if ("http_ingest_url" in fields_set and req.http_ingest_url is not None)
                else old.http.ingest_url
            )
            if not new_http_url and new_protocol == "http":
                new_http_url = f"http://127.0.0.1:8000/api/ingest/http/{new_device_id}"

            try:
                updated_cfg = DeviceConfig(
                    id=old.id,
                    device_id=new_device_id,
                    name=req.name if req.name is not None else old.name,
                    line_id=new_line_id,
                    device_type=req.device_type if req.device_type is not None else old.device_type,
                    description=req.description if req.description is not None else old.description,
                    protocol=new_protocol,
                    interval_seconds=(
                        req.interval_seconds if req.interval_seconds is not None else old.interval_seconds
                    ),
                    http=HttpTransportConfig(
                        ingest_url=new_http_url,
                        token=new_http_token,
                        headers=req.http_headers if req.http_headers is not None else dict(old.http.headers),
                        timeout_seconds=(
                            req.http_timeout_seconds
                            if req.http_timeout_seconds is not None
                            else old.http.timeout_seconds
                        ),
                    ),
                    mqtt=MqttTransportConfig(
                        broker_host=(
                            req.mqtt_broker_host if req.mqtt_broker_host is not None else old.mqtt.broker_host
                        ),
                        broker_port=(
                            req.mqtt_broker_port if req.mqtt_broker_port is not None else old.mqtt.broker_port
                        ),
                        topic=new_topic,
                        qos=req.mqtt_qos if req.mqtt_qos is not None else old.mqtt.qos,
                        retain=req.mqtt_retain if req.mqtt_retain is not None else old.mqtt.retain,
                        client_id=new_client_id,
                        use_tls=req.mqtt_use_tls if req.mqtt_use_tls is not None else old.mqtt.use_tls,
                        tls_insecure=(
                            req.mqtt_tls_insecure
                            if req.mqtt_tls_insecure is not None
                            else old.mqtt.tls_insecure
                        ),
                        username=req.mqtt_username if req.mqtt_username is not None else old.mqtt.username,
                        password=new_mqtt_password,
                        keepalive=(
                            req.mqtt_keepalive if req.mqtt_keepalive is not None else old.mqtt.keepalive
                        ),
                    ),
                    profile=req.profile if req.profile is not None else old.profile,
                    fault=old.fault,
                    created_at=old.created_at,
                    updated_at=utc_now(),
                )
            except ValueError as exc:
                raise FleetError(422, "VALIDATION_ERROR", str(exc)) from exc

            # Cleanly reset active transports so protocol/credential/URL changes take effect with zero leaks
            if was_running:
                await self._stop_task_unlocked(entry)
            else:
                await self._close_transports(entry)

            entry.config = updated_cfg
            self._save_state()
            self._append_log(
                config=updated_cfg,
                level="info",
                event="device_updated",
                summary=f"已更新设备配置 ({updated_cfg.protocol.upper()} · {updated_cfg.device_id})",
            )

            if was_running:
                entry.runtime.running = True
                entry.runtime.last_error = None
                self._refresh_runtime_state_label(entry)
                entry.task = asyncio.create_task(
                    self._device_loop(sim_id),
                    name=f"sim-device-{sim_id}",
                )

            return self._to_public_view(entry)

    async def clone_device(
        self,
        sim_id: str,
        req: CloneDeviceRequest | None = None,
    ) -> DevicePublicView:
        async with self._fleet_lock:
            source = self._get_entry(sim_id).config
            suffix = uuid4().hex[:4]
            new_device_id = (req.device_id if req and req.device_id else f"{source.device_id[:54]}-copy-{suffix}")
            new_sim_id = new_device_id
            while new_sim_id in self._devices:
                new_sim_id = f"{new_device_id[:55]}-{uuid4().hex[:4]}"
            new_name = req.name if req and req.name else f"{source.name} (副本)"

            cloned = source.model_copy(deep=True)
            cloned.id = new_sim_id
            cloned.device_id = new_device_id
            cloned.name = new_name
            cloned.http.token = ""  # Each device in ind-ops-mas has its own unique X-Device-Token
            cloned.mqtt.password = ""
            cloned.mqtt.topic = default_mqtt_topic(cloned.line_id, new_device_id)
            cloned.mqtt.client_id = f"sim-{new_device_id}"
            if source.http.ingest_url.endswith(f"/{source.device_id}"):
                cloned.http.ingest_url = (
                    source.http.ingest_url[: -len(source.device_id)] + new_device_id
                )
            cloned.fault = FaultConfig()
            cloned.created_at = utc_now()
            cloned.updated_at = cloned.created_at

            entry = _ManagedDevice(config=cloned, generator=self._new_generator())
            self._devices[new_sim_id] = entry
            self._save_state()
            self._append_log(
                config=cloned,
                level="info",
                event="device_cloned",
                summary=f"已从 {source.device_id} 克隆新模拟设备 {cloned.device_id}（已清空凭据待配对）",
            )
            return self._to_public_view(entry)

    async def delete_device(self, sim_id: str) -> str:
        async with self._fleet_lock:
            entry = self._get_entry(sim_id)
            async with entry.lock:
                await self._stop_task_unlocked(entry)
                cfg = entry.config
                del self._devices[sim_id]
                self._save_state()
                self._append_log(
                    config=cfg,
                    level="info",
                    event="device_deleted",
                    summary=f"已删除模拟设备 {cfg.name} ({cfg.device_id})",
                )
                return sim_id

    async def update_fault(self, sim_id: str, req: FaultUpdateRequest) -> DevicePublicView:
        entry = self._get_entry(sim_id)
        async with entry.lock:
            fault = entry.config.fault
            prev_mode = fault.mode

            if req.mode is not None:
                fault.mode = req.mode
            if req.severity is not None:
                fault.severity = req.severity
            if req.intensity is not None:
                fault.intensity = req.intensity
            if req.packet_loss_rate is not None:
                fault.packet_loss_rate = req.packet_loss_rate
            if req.drift_mode is not None:
                fault.drift_mode = req.drift_mode
            if req.auto_recover_seconds is not None:
                fault.auto_recover_seconds = req.auto_recover_seconds
            if req.clear_metric_overrides:
                fault.metric_overrides = {}
            elif req.metric_overrides is not None:
                fault.metric_overrides = dict(req.metric_overrides)

            now = utc_now()
            if fault.mode == FaultMode.NORMAL:
                fault.fault_started_at = None
                fault.recover_at = None
                entry.generator.reset_fault_state()
                entry.offline_logged = False
            else:
                if prev_mode != fault.mode or fault.fault_started_at is None:
                    fault.fault_started_at = now
                    entry.generator.reset_fault_state()
                    entry.offline_logged = False
                if fault.auto_recover_seconds > 0:
                    fault.recover_at = now + timedelta(seconds=fault.auto_recover_seconds)
                else:
                    fault.recover_at = None

            if fault.mode == FaultMode.OFFLINE and entry.mqtt_transport is not None:
                await entry.mqtt_transport.aclose()
                entry.mqtt_transport = None
                entry.runtime.mqtt_connected = False

            entry.config.updated_at = now
            self._save_state()
            self._refresh_runtime_state_label(entry)
            override_note = (
                f" · 手动覆盖 {len(fault.metric_overrides)} 项" if fault.metric_overrides else ""
            )
            self._append_log(
                config=entry.config,
                level="warn" if fault.mode != FaultMode.NORMAL else "info",
                event="fault_updated",
                summary=(
                    f"故障注入已切换为 {fault.mode.value} "
                    f"(severity={fault.severity}, intensity={fault.intensity:.1f}x"
                    + (f", auto_recover={fault.auto_recover_seconds:.0f}s" if fault.auto_recover_seconds > 0 else "")
                    + f"){override_note}"
                ),
            )
            return self._to_public_view(entry)

    async def reset_fault(
        self,
        sim_id: str,
        *,
        clear_overrides: bool = True,
    ) -> DevicePublicView:
        return await self.update_fault(
            sim_id,
            FaultUpdateRequest(
                mode=FaultMode.NORMAL,
                auto_recover_seconds=0.0,
                clear_metric_overrides=clear_overrides,
            ),
        )

    async def reset_all_faults(self) -> tuple[int, FleetSummary]:
        affected = 0
        for sim_id in list(self._devices.keys()):
            entry = self._devices.get(sim_id)
            if entry is None:
                continue
            if entry.config.fault.mode != FaultMode.NORMAL or entry.config.fault.metric_overrides:
                await self.reset_fault(sim_id, clear_overrides=True)
                affected += 1
        return affected, self.build_summary()

    async def reset_defaults(self) -> tuple[FleetSummary, list[DevicePublicView]]:
        async with self._fleet_lock:
            for entry in list(self._devices.values()):
                async with entry.lock:
                    await self._stop_task_unlocked(entry)
            self._devices.clear()
            for cfg in build_default_fleet():
                self._devices[cfg.id] = _ManagedDevice(
                    config=cfg,
                    generator=self._new_generator(),
                )
            self._save_state()
            return self.list_devices()

    def export_templates(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "sanitized": True,
            "exported_at": utc_now().isoformat(),
            "devices": [entry.config.to_sanitized_template() for entry in self._devices.values()],
        }

    async def import_templates(
        self,
        req: FleetImportRequest,
    ) -> tuple[int, FleetSummary, list[DevicePublicView]]:
        async with self._fleet_lock:
            validated: list[DeviceConfig] = []
            for idx, raw in enumerate(req.devices):
                try:
                    item = dict(raw)
                    # Strip any accidentally supplied secrets on template import only if missing? No, allow empty or provided valid config.
                    cfg = DeviceConfig.model_validate(item)
                    validated.append(cfg)
                except Exception as exc:
                    raise FleetError(
                        422,
                        "VALIDATION_ERROR",
                        f"Invalid device template at index {idx}: {exc}",
                    ) from exc

            if req.mode == "replace":
                for entry in list(self._devices.values()):
                    async with entry.lock:
                        await self._stop_task_unlocked(entry)
                self._devices.clear()

            imported_count = 0
            for cfg in validated:
                existing = self._devices.get(cfg.id)
                if existing is not None:
                    async with existing.lock:
                        await self._stop_task_unlocked(existing)
                self._devices[cfg.id] = _ManagedDevice(
                    config=cfg,
                    generator=self._new_generator(),
                )
                imported_count += 1

            self._save_state()
            summary, views = self.list_devices()
            return imported_count, summary, views

    def list_logs(
        self,
        *,
        sim_id: str | None = None,
        level: str | None = None,
        limit: int = 120,
    ) -> list[LogEntry]:
        items: list[LogEntry] = []
        for entry in self._logs:
            if sim_id and entry.sim_id != sim_id:
                continue
            if level and level != "all" and entry.level != level:
                continue
            items.append(entry)
            if len(items) >= limit:
                break
        return items

    def clear_logs(self) -> int:
        count = len(self._logs)
        self._logs.clear()
        return count

    async def shutdown(self) -> None:
        """Stop all running tasks and close every HTTP/MQTT transport cleanly."""
        for entry in list(self._devices.values()):
            async with entry.lock:
                await self._stop_task_unlocked(entry)


__all__ = ["FleetError", "FleetManager"]
