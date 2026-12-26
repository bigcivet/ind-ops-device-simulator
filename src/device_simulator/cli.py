"""CLI entrypoint for Industrial Device Simulator Studio."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

import uvicorn

from device_simulator.app import create_app
from device_simulator.config import SimulatorSettings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ind-ops-sim",
        description="Industrial Device Simulator Studio (HTTP & MQTT) for ind-ops-mas",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind host (default: SIM_HOST or 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default: SIM_PORT or 8090)",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Fleet JSON persistence path (default: SIM_STATE_FILE or data/device_simulator_fleet.json)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = SimulatorSettings.from_env(
        host=args.host,
        port=args.port,
        state_file=args.state_file,
    )
    app = create_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
