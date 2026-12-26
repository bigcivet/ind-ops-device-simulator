"""FastAPI application factory, REST API routes, no-store headers, and static UI serving."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from device_simulator import __version__
from device_simulator.config import SimulatorSettings
from device_simulator.engine import FleetError, FleetManager
from device_simulator.models import (
    FAULT_MODE_META,
    BatchActionResponse,
    CloneDeviceRequest,
    DeviceCreateRequest,
    DevicePublicView,
    DeviceUpdateRequest,
    FaultUpdateRequest,
    FleetImportRequest,
    FleetListResponse,
    LogListResponse,
    QuickPairRequest,
    QuickPairResponse,
    SendOnceResponse,
    utc_now,
)
from device_simulator.presets import DEVICE_TYPE_DEFAULTS
from device_simulator.quick_pair import parse_quick_pair_text

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    settings: SimulatorSettings | None = None,
    *,
    http_transport_override: httpx.AsyncBaseTransport | None = None,
    mqtt_client_factory: Callable[[str], Any] | None = None,
    seed: int | None = None,
) -> FastAPI:
    """Create the Industrial Device Simulator Studio FastAPI application."""
    cfg = settings or SimulatorSettings.from_env()
    manager = FleetManager(
        state_file=cfg.state_file,
        log_capacity=cfg.log_capacity,
        http_transport_override=http_transport_override,
        mqtt_client_factory=mqtt_client_factory,
        seed=seed,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = cfg
        app.state.fleet = manager
        try:
            yield
        finally:
            await manager.shutdown()

    app = FastAPI(
        title="Industrial Device Simulator Studio",
        version=__version__,
        description="Web-controlled MQTT & HTTP Industrial Device Simulator for ind-ops-mas",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.fleet = manager

    @app.middleware("http")
    async def _no_store_api_headers(request: Request, call_next: Callable[..., Any]) -> Any:
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(FleetError)
    async def _handle_fleet_error(_request: Request, exc: FleetError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"ok": False, "error_code": exc.code, "message": exc.message},
            headers={"Cache-Control": "no-store"},
        )

    def _fleet(request: Request) -> FleetManager:
        return request.app.state.fleet

    # ------------------------------------------------------------------
    # Health & Metadata
    # ------------------------------------------------------------------

    @app.get("/api/health", tags=["system"])
    async def health(request: Request) -> dict[str, Any]:
        summary = _fleet(request).build_summary()
        return {
            "status": "ok",
            "version": __version__,
            "state_file": str(cfg.state_file),
            "summary": summary.model_dump(mode="json"),
            "timestamp": utc_now().isoformat(),
        }

    @app.get("/api/meta", tags=["system"])
    async def meta() -> dict[str, Any]:
        return {
            "version": __version__,
            "fault_modes": FAULT_MODE_META,
            "device_types": DEVICE_TYPE_DEFAULTS,
            "protocol_contract": {
                "http_path_template": "/api/ingest/http/{device_id}",
                "http_auth_header": "X-Device-Token",
                "mqtt_default_topic_template": "factory/{line_id}/{device_id}/telemetry",
                "mqtt_canonical_topic_template": "factory/{line_id}/device/{device_id}/telemetry",
                "core_metrics": ["temperature", "vibration", "current", "rpm"],
            },
        }

    # ------------------------------------------------------------------
    # Fleet CRUD & Controls
    # ------------------------------------------------------------------

    @app.get("/api/devices", response_model=FleetListResponse, tags=["devices"])
    async def list_devices(request: Request) -> FleetListResponse:
        summary, devices = _fleet(request).list_devices()
        return FleetListResponse(summary=summary, devices=devices)

    @app.post(
        "/api/devices",
        response_model=DevicePublicView,
        status_code=status.HTTP_201_CREATED,
        tags=["devices"],
    )
    async def create_device(request: Request, payload: DeviceCreateRequest) -> DevicePublicView:
        return await _fleet(request).create_device(payload)

    @app.get("/api/devices/{sim_id}", response_model=DevicePublicView, tags=["devices"])
    async def get_device(request: Request, sim_id: str) -> DevicePublicView:
        return _fleet(request).get_device(sim_id)

    @app.patch("/api/devices/{sim_id}", response_model=DevicePublicView, tags=["devices"])
    async def update_device(
        request: Request,
        sim_id: str,
        payload: DeviceUpdateRequest,
    ) -> DevicePublicView:
        return await _fleet(request).update_device(sim_id, payload)

    @app.delete("/api/devices/{sim_id}", tags=["devices"])
    async def delete_device(request: Request, sim_id: str) -> dict[str, Any]:
        deleted_id = await _fleet(request).delete_device(sim_id)
        return {"ok": True, "deleted_id": deleted_id}

    @app.post(
        "/api/devices/{sim_id}/clone",
        response_model=DevicePublicView,
        status_code=status.HTTP_201_CREATED,
        tags=["devices"],
    )
    async def clone_device(
        request: Request,
        sim_id: str,
        payload: CloneDeviceRequest | None = None,
    ) -> DevicePublicView:
        return await _fleet(request).clone_device(sim_id, payload)

    @app.post("/api/devices/{sim_id}/start", response_model=DevicePublicView, tags=["control"])
    async def start_device(request: Request, sim_id: str) -> DevicePublicView:
        return await _fleet(request).start_device(sim_id)

    @app.post("/api/devices/{sim_id}/stop", response_model=DevicePublicView, tags=["control"])
    async def stop_device(request: Request, sim_id: str) -> DevicePublicView:
        return await _fleet(request).stop_device(sim_id)

    @app.post("/api/devices/{sim_id}/send-once", response_model=SendOnceResponse, tags=["control"])
    async def send_once(request: Request, sim_id: str) -> SendOnceResponse:
        return await _fleet(request).send_once(sim_id)

    @app.post("/api/devices/{sim_id}/fault", response_model=DevicePublicView, tags=["fault"])
    async def update_fault(
        request: Request,
        sim_id: str,
        payload: FaultUpdateRequest,
    ) -> DevicePublicView:
        return await _fleet(request).update_fault(sim_id, payload)

    @app.post("/api/devices/{sim_id}/fault/reset", response_model=DevicePublicView, tags=["fault"])
    async def reset_fault(
        request: Request,
        sim_id: str,
        clear_overrides: bool = True,
    ) -> DevicePublicView:
        return await _fleet(request).reset_fault(sim_id, clear_overrides=clear_overrides)

    # ------------------------------------------------------------------
    # Fleet Batch Actions, Templates & Quick Pair
    # ------------------------------------------------------------------

    @app.post("/api/fleet/start-all", response_model=BatchActionResponse, tags=["fleet"])
    async def start_all(request: Request) -> BatchActionResponse:
        affected, summary = await _fleet(request).start_all()
        return BatchActionResponse(ok=True, affected=affected, summary=summary)

    @app.post("/api/fleet/stop-all", response_model=BatchActionResponse, tags=["fleet"])
    async def stop_all(request: Request) -> BatchActionResponse:
        affected, summary = await _fleet(request).stop_all()
        return BatchActionResponse(ok=True, affected=affected, summary=summary)

    @app.post("/api/fleet/reset-faults", response_model=BatchActionResponse, tags=["fleet"])
    async def reset_all_faults(request: Request) -> BatchActionResponse:
        affected, summary = await _fleet(request).reset_all_faults()
        return BatchActionResponse(ok=True, affected=affected, summary=summary)

    @app.post("/api/fleet/reset-defaults", response_model=FleetListResponse, tags=["fleet"])
    async def reset_defaults(request: Request) -> FleetListResponse:
        summary, devices = await _fleet(request).reset_defaults()
        return FleetListResponse(summary=summary, devices=devices)

    @app.get("/api/fleet/export", tags=["fleet"])
    async def export_templates(request: Request) -> dict[str, Any]:
        return _fleet(request).export_templates()

    @app.post("/api/fleet/import", tags=["fleet"])
    async def import_templates(request: Request, payload: FleetImportRequest) -> dict[str, Any]:
        count, summary, devices = await _fleet(request).import_templates(payload)
        return {
            "ok": True,
            "imported": count,
            "summary": summary.model_dump(mode="json"),
            "devices": [d.model_dump(mode="json") for d in devices],
        }

    @app.post("/api/quick-pair/parse", response_model=QuickPairResponse, tags=["pairing"])
    async def quick_pair_parse(payload: QuickPairRequest) -> QuickPairResponse:
        return parse_quick_pair_text(payload.raw_text)

    # ------------------------------------------------------------------
    # Live Telemetry Logs
    # ------------------------------------------------------------------

    @app.get("/api/logs", response_model=LogListResponse, tags=["logs"])
    async def list_logs(
        request: Request,
        sim_id: str | None = None,
        level: str | None = None,
        limit: Annotated[int, Query(ge=1, le=400)] = 120,
    ) -> LogListResponse:
        logs = _fleet(request).list_logs(sim_id=sim_id, level=level, limit=limit)
        return LogListResponse(total=len(logs), logs=logs)

    @app.delete("/api/logs", tags=["logs"])
    async def clear_logs(request: Request) -> dict[str, Any]:
        cleared = _fleet(request).clear_logs()
        return {"ok": True, "cleared": cleared}

    # ------------------------------------------------------------------
    # Static Studio UI
    # ------------------------------------------------------------------

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app


__all__ = ["STATIC_DIR", "create_app"]
