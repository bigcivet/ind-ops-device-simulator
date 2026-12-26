"""Atomic JSON persistence for the simulator device fleet with thread-safe locking."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from device_simulator.models import DeviceConfig, utc_now

logger = logging.getLogger(__name__)


class FleetPersistence:
    """Loads and atomically saves the simulator fleet state to disk safely."""

    def __init__(self, state_file: Path) -> None:
        self._state_file = Path(state_file)
        self._io_lock = threading.Lock()

    @property
    def state_file(self) -> Path:
        return self._state_file

    def exists(self) -> bool:
        return self._state_file.exists()

    def load(self) -> list[DeviceConfig] | None:
        """Load persisted fleet devices, or return None if state file does not exist."""
        with self._io_lock:
            if not self._state_file.exists():
                return None
            raw_text = self._state_file.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        raw_devices = data.get("devices") if isinstance(data, dict) else data
        if not isinstance(raw_devices, list):
            raise ValueError("Invalid fleet state file: expected 'devices' list.")
        return [DeviceConfig.model_validate(item) for item in raw_devices]

    def save(self, devices: list[DeviceConfig]) -> None:
        """Atomically persist fleet devices to JSON under a file I/O lock."""
        payload: dict[str, Any] = {
            "schema_version": 1,
            "updated_at": utc_now().isoformat(),
            "devices": [dev.model_dump(mode="json") for dev in devices],
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)

        with self._io_lock:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".fleet-",
                suffix=".tmp",
                dir=str(self._state_file.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(serialized)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, self._state_file)
            except Exception:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise


__all__ = ["FleetPersistence"]
