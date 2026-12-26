"""Tests for all 10 fault injection modes, severity/intensity, overrides, and auto-recovery."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from device_simulator.engine import FleetManager
from device_simulator.generator import DeviceTelemetryGenerator
from device_simulator.models import (
    DeviceConfig,
    FaultConfig,
    FaultMode,
    FaultUpdateRequest,
    MetricOverride,
    TelemetryProfile,
    utc_now,
)
from device_simulator.presets import build_default_fleet


def _cnc_device() -> DeviceConfig:
    return build_default_fleet()[0]


def _press_device() -> DeviceConfig:
    return build_default_fleet()[2]


def test_normal_mode_stays_within_safe_envelope() -> None:
    cfg = _cnc_device()
    gen = DeviceTelemetryGenerator(seed=42)
    frame = gen.generate(cfg)

    assert not frame.is_anomaly
    assert frame.status_hint == "running"
    assert frame.temperature < cfg.profile.temp_threshold
    assert frame.vibration < cfg.profile.vibration_threshold
    assert frame.current < cfg.profile.current_threshold
    assert frame.health_score >= 85.0
    assert {"spindle_load", "coolant_temp", "coolant_flow", "torque"} <= set(frame.extra.keys())


def test_overheat_ramp_progressively_rises() -> None:
    cfg = _cnc_device()
    cfg.fault = FaultConfig(mode=FaultMode.OVERHEAT_RAMP, severity="critical", intensity=1.2)
    gen = DeviceTelemetryGenerator(seed=7)

    temps = [gen.generate(cfg).temperature for _ in range(5)]
    assert temps[0] > cfg.profile.temp_threshold
    assert temps[-1] > temps[0]


def test_overheat_spike_warning_vs_critical() -> None:
    cfg_warn = _cnc_device()
    cfg_warn.fault = FaultConfig(mode=FaultMode.OVERHEAT_SPIKE, severity="warning", intensity=1.0)
    warn_frame = DeviceTelemetryGenerator(seed=11).generate(cfg_warn)

    cfg_crit = _cnc_device()
    cfg_crit.fault = FaultConfig(mode=FaultMode.OVERHEAT_SPIKE, severity="critical", intensity=1.5)
    crit_frame = DeviceTelemetryGenerator(seed=11).generate(cfg_crit)

    assert warn_frame.temperature > cfg_warn.profile.temp_threshold
    assert crit_frame.temperature > warn_frame.temperature
    assert crit_frame.status_hint == "fault"
    assert crit_frame.is_anomaly


def test_high_vibration_fault() -> None:
    cfg = _cnc_device()
    cfg.fault = FaultConfig(mode=FaultMode.HIGH_VIBRATION, severity="critical", intensity=1.3)
    frame = DeviceTelemetryGenerator(seed=3).generate(cfg)

    assert frame.vibration > cfg.profile.vibration_threshold * 1.3
    assert frame.is_anomaly
    assert frame.status_hint == "fault"


def test_overcurrent_fault_and_rpm_sag() -> None:
    cfg = _cnc_device()
    cfg.fault = FaultConfig(mode=FaultMode.OVERCURRENT, severity="critical", intensity=1.2)
    frame = DeviceTelemetryGenerator(seed=5).generate(cfg)

    assert frame.current > cfg.profile.current_threshold * 1.2
    assert frame.rpm < cfg.profile.nominal_rpm
    assert frame.extra["torque"] > 60.0
    assert frame.is_anomaly


def test_pressure_drop_on_hydraulic_and_plain_devices() -> None:
    # Hydraulic press has hydraulic_pressure & oil_pressure
    press = _press_device()
    press.fault = FaultConfig(mode=FaultMode.PRESSURE_DROP, severity="critical", intensity=1.2)
    frame = DeviceTelemetryGenerator(seed=13).generate(press)

    assert frame.extra["hydraulic_pressure"] < 12.0
    assert frame.extra["oil_pressure"] < 4.2
    assert frame.is_anomaly

    # Plain device with no pressure extra metrics still emits synthetic oil_pressure drop
    plain = DeviceConfig(
        id="plain-01",
        device_id="plain-01",
        name="Plain Machine",
        protocol="http",
        profile=TelemetryProfile(extra_metrics=[]),
        fault=FaultConfig(mode=FaultMode.PRESSURE_DROP, severity="critical"),
    )
    plain_frame = DeviceTelemetryGenerator(seed=13).generate(plain)
    assert "oil_pressure" in plain_frame.extra
    assert plain_frame.extra["oil_pressure"] < 2.5


def test_sensor_drift_drift_and_freeze_modes() -> None:
    # Drift mode climbs monotonically
    cfg_drift = _cnc_device()
    cfg_drift.fault = FaultConfig(
        mode=FaultMode.SENSOR_DRIFT,
        drift_mode="drift",
        severity="critical",
        intensity=1.0,
    )
    gen_drift = DeviceTelemetryGenerator(seed=19)
    samples = [gen_drift.generate(cfg_drift) for _ in range(6)]
    assert samples[-1].temperature > samples[0].temperature + 10.0
    assert samples[-1].vibration > samples[0].vibration + 1.5

    # Freeze mode repeats exact identical numbers every step
    cfg_freeze = _cnc_device()
    gen_freeze = DeviceTelemetryGenerator(seed=19)
    first_normal = gen_freeze.generate(cfg_freeze)
    cfg_freeze.fault = FaultConfig(mode=FaultMode.SENSOR_DRIFT, drift_mode="freeze")
    frozen_1 = gen_freeze.generate(cfg_freeze)
    frozen_2 = gen_freeze.generate(cfg_freeze)
    frozen_3 = gen_freeze.generate(cfg_freeze)

    assert frozen_1.temperature == first_normal.temperature
    assert frozen_1.temperature == frozen_2.temperature == frozen_3.temperature
    assert frozen_1.vibration == frozen_2.vibration == frozen_3.vibration
    assert frozen_1.extra == frozen_2.extra == frozen_3.extra


def test_compound_critical_triggers_multi_metric_breach() -> None:
    cfg = _cnc_device()
    cfg.fault = FaultConfig(mode=FaultMode.COMPOUND_CRITICAL, severity="critical", intensity=1.2)
    frame = DeviceTelemetryGenerator(seed=23).generate(cfg)

    assert frame.temperature >= cfg.profile.temp_threshold * 1.15
    assert frame.vibration >= cfg.profile.vibration_threshold * 1.30
    assert frame.current >= cfg.profile.current_threshold * 1.20
    assert frame.rpm < cfg.profile.nominal_rpm * 0.65
    assert frame.health_score < 20.0
    assert frame.status_hint == "fault"
    assert frame.is_anomaly


def test_manual_metric_overrides_and_physical_clamping() -> None:
    cfg = _cnc_device()
    cfg.fault = FaultConfig(
        mode=FaultMode.NORMAL,
        metric_overrides={
            "temperature": MetricOverride(mode="fixed", value=118.5),
            "current": MetricOverride(mode="offset", value=25.0),
            "rpm": MetricOverride(mode="fixed", value=99999.0),  # clamped to 30000
            "spindle_load": MetricOverride(mode="fixed", value=97.3),
            "custom_pressure": MetricOverride(mode="fixed", value=1.25),
        },
    )
    frame = DeviceTelemetryGenerator(seed=29).generate(cfg)

    assert frame.temperature == 118.5
    assert frame.current > cfg.profile.nominal_current + 20.0
    assert frame.rpm == 30000.0
    assert frame.extra["spindle_load"] == 97.3
    assert frame.extra["custom_pressure"] == 1.25
    assert frame.is_anomaly


def test_packet_loss_offline_auto_recover_and_reset_all(tmp_path: Path) -> None:
    async def _run() -> None:
        received: list[dict] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            received.append({"url": str(request.url)})
            return httpx.Response(200, json={"ok": True, "health_score": 95.0, "device_status": "running"})

        manager = FleetManager(
            tmp_path / "fleet.json",
            http_transport_override=httpx.MockTransport(_handler),
            seed=42,
        )
        try:
            # Packet loss with high drop rate
            await manager.update_fault(
                "sim-cnc-01",
                FaultUpdateRequest(mode=FaultMode.PACKET_LOSS, packet_loss_rate=0.95),
            )
            outcomes = [(await manager.send_once("sim-cnc-01")).outcome for _ in range(15)]
            assert "dropped" in outcomes
            dev_view = manager.get_device("sim-cnc-01")
            assert dev_view.runtime.dropped_count >= 10

            # Offline mode skips sending completely
            sent_before = len(received)
            await manager.update_fault("sim-cnc-01", FaultUpdateRequest(mode=FaultMode.OFFLINE))
            off_res = await manager.send_once("sim-cnc-01")
            assert off_res.outcome == "offline"
            assert len(received) == sent_before

            # Auto-recovery timer expiration
            await manager.update_fault(
                "sim-cnc-01",
                FaultUpdateRequest(mode=FaultMode.OVERHEAT_SPIKE, auto_recover_seconds=1.0),
            )
            # Simulate timer elapsed
            manager._devices["sim-cnc-01"].config.fault.recover_at = utc_now() - timedelta(seconds=1)
            recovered = manager.get_device("sim-cnc-01")
            assert recovered.fault.mode == FaultMode.NORMAL
            assert recovered.fault.recover_at is None

            # Reset all faults clears both fault mode and manual overrides
            await manager.update_fault(
                "sim-cnc-01",
                FaultUpdateRequest(
                    mode=FaultMode.HIGH_VIBRATION,
                    metric_overrides={"temperature": MetricOverride(mode="fixed", value=99.0)},
                ),
            )
            affected, summary = await manager.reset_all_faults()
            assert affected == 1
            assert summary.faulted_devices == 0
            clean = manager.get_device("sim-cnc-01")
            assert clean.fault.mode == FaultMode.NORMAL
            assert clean.fault.metric_overrides == {}
        finally:
            await manager.shutdown()

    asyncio.run(_run())


def test_fault_mode_coverage_exact_ten() -> None:
    assert len(list(FaultMode)) == 10
    expected = {
        "normal",
        "overheat_ramp",
        "overheat_spike",
        "high_vibration",
        "overcurrent",
        "pressure_drop",
        "sensor_drift",
        "packet_loss",
        "offline",
        "compound_critical",
    }
    assert {m.value for m in FaultMode} == expected


@pytest.mark.parametrize("intensity", [0.5, 0.7, 0.9, 1.0, 2.0])
def test_pressure_drop_warning_strictly_below_min_threshold_at_low_intensity(intensity: float) -> None:
    press = _press_device()
    press.fault = FaultConfig(
        mode=FaultMode.PRESSURE_DROP,
        severity="warning",
        intensity=intensity,
    )
    gen = DeviceTelemetryGenerator(seed=101)
    for _ in range(5):
        frame = gen.generate(press)
        assert frame.extra["hydraulic_pressure"] < 12.0
        assert frame.extra["oil_pressure"] < 4.2
        assert frame.is_anomaly


def test_sensor_drift_mode_switch_resets_step_and_frozen_baseline() -> None:
    cfg = _cnc_device()
    gen = DeviceTelemetryGenerator(seed=31)
    # Run several steps in drift mode so temperature climbs strongly
    cfg.fault = FaultConfig(mode=FaultMode.SENSOR_DRIFT, drift_mode="drift", severity="critical")
    drifted = [gen.generate(cfg) for _ in range(6)]
    assert drifted[-1].temperature > drifted[0].temperature + 10.0

    # Switch to freeze -> baseline freezes at last sample without continuing to drift
    cfg.fault = FaultConfig(mode=FaultMode.SENSOR_DRIFT, drift_mode="freeze", severity="critical")
    f1 = gen.generate(cfg)
    f2 = gen.generate(cfg)
    assert f1.temperature == f2.temperature == drifted[-1].temperature

    # Switch back to drift -> step counter resets to 1 (does not continue from step 7)
    cfg.fault = FaultConfig(mode=FaultMode.SENSOR_DRIFT, drift_mode="drift", severity="critical")
    restarted = gen.generate(cfg)
    assert restarted.temperature < drifted[-1].temperature


def test_extra_metric_huge_offset_remains_finite() -> None:
    import math

    cfg = _cnc_device()
    cfg.fault = FaultConfig(
        mode=FaultMode.NORMAL,
        metric_overrides={"spindle_load": MetricOverride(mode="offset", value=1e308)},
    )
    frame = DeviceTelemetryGenerator(seed=42).generate(cfg)
    assert math.isfinite(frame.extra["spindle_load"])
    assert frame.extra["spindle_load"] <= 1e9


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
