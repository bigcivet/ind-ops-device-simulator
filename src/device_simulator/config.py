"""Runtime configuration resolved from CLI flags and environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_HOST: Final[str] = "127.0.0.1"
DEFAULT_PORT: Final[int] = 8090
DEFAULT_STATE_FILE: Final[str] = "data/device_simulator_fleet.json"
DEFAULT_LOG_CAPACITY: Final[int] = 400


@dataclass(frozen=True)
class SimulatorSettings:
    """Resolved runtime configuration for the simulator server."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    state_file: Path = Path(DEFAULT_STATE_FILE)
    log_capacity: int = DEFAULT_LOG_CAPACITY
    trusted_hosts: tuple[str, ...] = ()

    @classmethod
    def from_env(
        cls,
        *,
        host: str | None = None,
        port: int | None = None,
        state_file: str | Path | None = None,
        trusted_hosts: tuple[str, ...] | None = None,
    ) -> SimulatorSettings:
        resolved_host = (host or os.environ.get("SIM_HOST") or DEFAULT_HOST).strip() or DEFAULT_HOST
        raw_port = port if port is not None else os.environ.get("SIM_PORT")
        if raw_port is None or str(raw_port).strip() == "":
            resolved_port = DEFAULT_PORT
        else:
            resolved_port = int(raw_port)
            if not (1 <= resolved_port <= 65535):
                raise ValueError(f"SIM_PORT must be between 1 and 65535, got {resolved_port}.")

        raw_state = (
            state_file
            if state_file is not None
            else os.environ.get("SIM_STATE_FILE") or DEFAULT_STATE_FILE
        )
        resolved_state = Path(str(raw_state)).expanduser()

        if trusted_hosts is not None:
            resolved_trusted = tuple(h.strip().lower() for h in trusted_hosts if h.strip())
        else:
            raw_trusted = os.environ.get("SIM_TRUSTED_HOSTS", "")
            resolved_trusted = tuple(
                part.strip().lower() for part in raw_trusted.split(",") if part.strip()
            )

        return cls(
            host=resolved_host,
            port=resolved_port,
            state_file=resolved_state,
            trusted_hosts=resolved_trusted,
        )


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_LOG_CAPACITY",
    "DEFAULT_PORT",
    "DEFAULT_STATE_FILE",
    "SimulatorSettings",
]
