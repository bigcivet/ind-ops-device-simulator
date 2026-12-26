"""Physics-inspired telemetry generator with 10 manual fault modes and ind-ops-mas alignment."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from device_simulator.models import (
    CORE_METRIC_BOUNDS,
    DeviceConfig,
    ExtraMetricSpec,
    FaultConfig,
    FaultMode,
    TelemetryProfile,
    utc_now,
)

PRESSURE_RELATED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "oil_pressure",
        "hydraulic_pressure",
        "air_pressure",
        "pressure",
        "flow_rate",
        "coolant_flow",
        "oil_level",
        "vacuum",
    }
)

THERMAL_EXTRA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "oil_temp",
        "oil_temperature",
        "bearing_temp",
        "coolant_temp",
    }
)

LOAD_EXTRA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "spindle_load",
        "load_rate",
        "torque",
        "power",
        "active_power",
    }
)

MAX_SAFE_EXTRA_MAGNITUDE: Final[float] = 1e9


@dataclass(frozen=True)
class GeneratedTelemetry:
    """Single generated telemetry frame with core metrics, extra metrics, and health score."""

    device_id: str
    line_id: str
    ts: datetime
    temperature: float
    vibration: float
    current: float
    rpm: float
    extra: dict[str, float]
    health_score: float
    is_anomaly: bool
    status_hint: str

    def to_http_payload(self) -> dict[str, Any]:
        """Serialize to ind-ops-mas ``POST /api/ingest/http/{device_id}`` contract."""
        payload: dict[str, Any] = {
            "temperature": self.temperature,
            "vibration": self.vibration,
            "current": self.current,
            "rpm": self.rpm,
            "timestamp": self.ts.isoformat().replace("+00:00", "Z"),
            "status_hint": self.status_hint,
        }
        if self.extra:
            payload["extra"] = dict(self.extra)
        return payload

    def to_mqtt_payload(self) -> dict[str, Any]:
        """Serialize to ind-ops-mas ``TelemetryPayload`` MQTT contract."""
        return {
            "device_id": self.device_id,
            "line_id": self.line_id,
            "ts": self.ts.isoformat().replace("+00:00", "Z"),
            "temperature": self.temperature,
            "vibration": self.vibration,
            "current": self.current,
            "rpm": self.rpm,
            "health_score": self.health_score,
            "is_anomaly": self.is_anomaly,
            "extra": dict(self.extra),
        }


def _clamp(value: float, low: float | None, high: float | None) -> float:
    if not math.isfinite(value):
        if low is not None and math.isfinite(low):
            return low
        return 0.0
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _safe_finite(value: float, fallback: float = 0.0) -> float:
    if not math.isfinite(value):
        return fallback if math.isfinite(fallback) else 0.0
    return max(-MAX_SAFE_EXTRA_MAGNITUDE, min(MAX_SAFE_EXTRA_MAGNITUDE, value))


def assess_health(
    *,
    temperature: float,
    vibration: float,
    current: float,
    rpm: float,
    extra: dict[str, float],
    profile: TelemetryProfile,
) -> tuple[float, bool, str]:
    """Mirror ind-ops-mas ``compute_health_and_anomaly`` scoring and status hint."""
    penalty = 0.0
    highest_sev = 0  # 0=info, 1=warning, 2=critical

    # Temperature
    if profile.temp_threshold > 0:
        r = temperature / profile.temp_threshold
        if r > 1.0:
            highest_sev = max(highest_sev, 2 if r >= 1.15 else 1)
            penalty += min(45.0, 22.0 + (r - 1.0) * 110.0)
        elif r > 0.85:
            penalty += (r - 0.85) * 40.0

    # Vibration
    if profile.vibration_threshold > 0:
        r = vibration / profile.vibration_threshold
        if r > 1.0:
            highest_sev = max(highest_sev, 2 if r >= 1.30 else 1)
            penalty += min(45.0, 22.0 + (r - 1.0) * 95.0)
        elif r > 0.82:
            penalty += (r - 0.82) * 35.0

    # Current
    if profile.current_threshold > 0:
        r = current / profile.current_threshold
        if r > 1.0:
            highest_sev = max(highest_sev, 2 if r >= 1.20 else 1)
            penalty += min(42.0, 20.0 + (r - 1.0) * 105.0)
        elif r > 0.85:
            penalty += (r - 0.85) * 35.0

    # RPM
    eff_min = (
        profile.rpm_min_threshold
        if (profile.rpm_min_threshold is not None and profile.rpm_min_threshold > 0)
        else (profile.nominal_rpm * 0.55 if profile.nominal_rpm > 0 else None)
    )
    if eff_min is not None and rpm < eff_min:
        denom = profile.nominal_rpm if profile.nominal_rpm > 0 else eff_min / 0.55
        rpm_ratio = rpm / max(denom, 1.0)
        highest_sev = max(highest_sev, 2 if (rpm < eff_min * 0.65 or rpm_ratio < 0.35) else 1)
        penalty += min(42.0, 20.0 + max(0.0, 0.55 - rpm_ratio) * 65.0)

    if profile.rpm_max_threshold is not None and profile.rpm_max_threshold > 0 and rpm > profile.rpm_max_threshold:
        over = rpm / profile.rpm_max_threshold
        highest_sev = max(highest_sev, 2 if over >= 1.15 else 1)
        penalty += min(42.0, 20.0 + (over - 1.0) * 95.0)

    # Extra metrics
    specs_by_key = {spec.key: spec for spec in profile.extra_metrics}
    for key, val in extra.items():
        spec = specs_by_key.get(key)
        if spec is None:
            continue
        if spec.max_threshold is not None and val > spec.max_threshold:
            if spec.max_threshold > 0:
                ratio = val / spec.max_threshold
                highest_sev = max(highest_sev, 2 if ratio >= 1.15 else 1)
                penalty += min(40.0, 20.0 + (ratio - 1.0) * 100.0)
            else:
                overshoot = (val - spec.max_threshold) / max(abs(spec.max_threshold), 1.0)
                highest_sev = max(highest_sev, 2 if overshoot >= 0.15 else 1)
                penalty += min(40.0, 20.0 + overshoot * 100.0)
        elif spec.min_threshold is not None and val < spec.min_threshold:
            undershoot = (spec.min_threshold - val) / max(abs(spec.min_threshold), 1.0)
            highest_sev = max(highest_sev, 2 if undershoot >= 0.15 else 1)
            penalty += min(40.0, 20.0 + undershoot * 100.0)

    score = round(max(0.0, min(100.0, 100.0 - penalty)), 2)
    is_anomaly = highest_sev > 0
    if highest_sev >= 2:
        status_hint = "fault"
    elif highest_sev == 1:
        status_hint = "warning"
    else:
        status_hint = "running"
    return score, is_anomaly, status_hint


class DeviceTelemetryGenerator:
    """Stateful per-device telemetry sample generator with fault progression & freeze support."""

    def __init__(self, *, seed: int | None = None) -> None:
        self._rng = random.Random(seed)
        self._step = 0
        self._fault_step = 0
        self._active_mode: FaultMode = FaultMode.NORMAL
        self._active_drift_mode: str = "drift"
        self._phase = self._rng.uniform(0.0, 2.0 * math.pi)
        self._last_sample: tuple[float, float, float, float, dict[str, float]] | None = None
        self._frozen_sample: tuple[float, float, float, float, dict[str, float]] | None = None

    def reset_fault_state(self) -> None:
        """Reset fault progression and frozen sensor snapshot."""
        self._fault_step = 0
        self._frozen_sample = None

    def should_drop_packet(self, fault: FaultConfig) -> bool:
        """Return True when ``packet_loss`` drops the current frame."""
        if fault.mode != FaultMode.PACKET_LOSS:
            return False
        return self._rng.random() < fault.packet_loss_rate

    def generate(
        self,
        config: DeviceConfig,
        *,
        ts: datetime | None = None,
    ) -> GeneratedTelemetry:
        """Generate the next telemetry sample for ``config``."""
        now = ts or utc_now()
        profile = config.profile
        fault = config.fault

        if fault.mode != self._active_mode or (
            fault.mode == FaultMode.SENSOR_DRIFT and fault.drift_mode != self._active_drift_mode
        ):
            self._active_mode = fault.mode
            self._active_drift_mode = fault.drift_mode
            self._fault_step = 0
            self._frozen_sample = None

        self._step += 1
        self._phase += 0.35
        wave = math.sin(self._phase)
        slow_wave = math.cos(self._phase * 0.45 + 0.5)

        # Baseline normal operating sample
        temp = profile.nominal_temp + wave * 1.3 + self._rng.gauss(0.0, profile.temp_std)
        vib = profile.nominal_vibration + abs(wave) * 0.20 + self._rng.gauss(0.0, profile.vibration_std)
        curr = profile.nominal_current + wave * 0.75 + self._rng.gauss(0.0, profile.current_std)
        rpm = profile.nominal_rpm + wave * 18.0 + slow_wave * 9.0 + self._rng.gauss(0.0, profile.rpm_std)

        extra_specs: dict[str, ExtraMetricSpec] = {s.key: s for s in profile.extra_metrics}
        extra: dict[str, float] = {}
        for spec in profile.extra_metrics:
            val = spec.nominal + wave * (spec.std * 0.8) + self._rng.gauss(0.0, spec.std)
            extra[spec.key] = _clamp(val, spec.min_value, spec.max_value)

        if fault.mode != FaultMode.NORMAL:
            self._fault_step += 1

        is_crit = fault.severity == "critical"
        intensity = fault.intensity

        if fault.mode == FaultMode.OVERHEAT_RAMP:
            step_progress = min(1.0, 0.25 + 0.15 * self._fault_step)
            base_mult = (1.16 if is_crit else 1.05) + (0.14 if is_crit else 0.06) * step_progress * intensity
            temp = max(temp, profile.temp_threshold * base_mult + self._rng.gauss(0.0, 0.5))
            vib = max(vib, profile.vibration_threshold * (0.80 + 0.10 * step_progress))
            for k, spec in extra_specs.items():
                if k in THERMAL_EXTRA_KEYS:
                    target = (spec.max_threshold or spec.nominal * 1.25) * (
                        (1.10 if is_crit else 1.03) + 0.08 * step_progress * intensity
                    )
                    extra[k] = _clamp(target, spec.min_value, spec.max_value)
                elif k == "coolant_flow":
                    floor = spec.min_threshold or spec.nominal * 0.6
                    extra[k] = _clamp(
                        floor * max(0.35, 0.85 - 0.12 * self._fault_step),
                        spec.min_value,
                        spec.max_value,
                    )

        elif fault.mode == FaultMode.OVERHEAT_SPIKE:
            mult = (1.24 if is_crit else 1.08) * (0.88 + 0.12 * intensity)
            temp = profile.temp_threshold * mult + abs(self._rng.gauss(0.0, 0.8))
            for k, spec in extra_specs.items():
                if k in THERMAL_EXTRA_KEYS:
                    target = (spec.max_threshold or spec.nominal * 1.3) * (1.22 if is_crit else 1.08)
                    extra[k] = _clamp(target, spec.min_value, spec.max_value)

        elif fault.mode == FaultMode.HIGH_VIBRATION:
            mult = (1.52 if is_crit else 1.16) * (0.85 + 0.15 * intensity)
            vib = profile.vibration_threshold * mult + abs(self._rng.gauss(0.0, 0.35))
            temp = max(temp, profile.temp_threshold * (0.93 if is_crit else 0.88))
            for k, spec in extra_specs.items():
                if k == "noise":
                    target = (spec.max_threshold or spec.nominal * 1.2) * (1.16 if is_crit else 1.05)
                    extra[k] = _clamp(target, spec.min_value, spec.max_value)
                elif k == "bearing_temp":
                    target = (spec.max_threshold or spec.nominal * 1.25) * (1.12 if is_crit else 1.02)
                    extra[k] = _clamp(target, spec.min_value, spec.max_value)

        elif fault.mode == FaultMode.OVERCURRENT:
            mult = (1.34 if is_crit else 1.11) * (0.86 + 0.14 * intensity)
            curr = profile.current_threshold * mult + abs(self._rng.gauss(0.0, 0.6))
            temp = max(temp, profile.temp_threshold * (0.95 if is_crit else 0.89))
            rpm = rpm * (0.80 if is_crit else 0.90)
            for k, spec in extra_specs.items():
                if k in LOAD_EXTRA_KEYS:
                    target = (spec.max_threshold or spec.nominal * 1.3) * (1.18 if is_crit else 1.06)
                    extra[k] = _clamp(target, spec.min_value, spec.max_value)

        elif fault.mode == FaultMode.PRESSURE_DROP:
            # Guarantee monotonic drop strictly below min_threshold across full intensity [0.5..3.0]
            drop_depth = (0.36 if is_crit else 0.14) * min(2.0, max(0.5, intensity))
            factor = max(0.15, 1.0 - drop_depth)
            matched_pressure = False
            for k, spec in extra_specs.items():
                if k in PRESSURE_RELATED_KEYS:
                    matched_pressure = True
                    ref = spec.min_threshold if spec.min_threshold is not None else spec.nominal * 0.7
                    jitter = abs(self._rng.gauss(0.0, spec.std * 0.4))
                    target = ref * factor - jitter
                    if spec.min_threshold is not None and spec.min_threshold > 0:
                        target = min(target, spec.min_threshold * 0.96)
                    extra[k] = _clamp(target, spec.min_value, spec.max_value)
            if not matched_pressure:
                extra["oil_pressure"] = round(max(0.1, 4.2 * max(0.12, factor - 0.15)), 2)
            vib = max(vib, profile.vibration_threshold * (1.06 if is_crit else 0.92))
            curr = curr * (0.88 if is_crit else 0.94)

        elif fault.mode == FaultMode.SENSOR_DRIFT:
            if fault.drift_mode == "freeze":
                if self._frozen_sample is None:
                    if self._last_sample is not None:
                        self._frozen_sample = (
                            self._last_sample[0],
                            self._last_sample[1],
                            self._last_sample[2],
                            self._last_sample[3],
                            dict(self._last_sample[4]),
                        )
                    else:
                        self._frozen_sample = (
                            profile.nominal_temp,
                            profile.nominal_vibration,
                            profile.nominal_current,
                            profile.nominal_rpm,
                            {k: s.nominal for k, s in extra_specs.items()},
                        )
                temp, vib, curr, rpm, frozen_extra = self._frozen_sample
                extra = dict(frozen_extra)
            else:
                sev_mult = 1.6 if is_crit else 0.9
                steps = self._fault_step
                temp = temp + 2.4 * sev_mult * intensity * steps
                vib = vib + 0.42 * sev_mult * intensity * steps
                curr = curr + 1.5 * sev_mult * intensity * steps
                for k, spec in extra_specs.items():
                    drift_delta = max(abs(spec.nominal) * 0.04, spec.std * 1.5) * sev_mult * intensity * steps
                    extra[k] = _clamp(extra[k] + drift_delta, spec.min_value, spec.max_value)

        elif fault.mode == FaultMode.COMPOUND_CRITICAL:
            scale = 0.90 + 0.10 * intensity
            temp = profile.temp_threshold * 1.30 * scale + abs(self._rng.gauss(0.0, 0.9))
            vib = profile.vibration_threshold * 1.62 * scale + abs(self._rng.gauss(0.0, 0.4))
            curr = profile.current_threshold * 1.38 * scale + abs(self._rng.gauss(0.0, 0.8))
            rpm = profile.nominal_rpm * max(0.25, 0.48 / max(0.8, intensity * 0.85))
            for k, spec in extra_specs.items():
                if k in PRESSURE_RELATED_KEYS:
                    ref = spec.min_threshold if spec.min_threshold is not None else spec.nominal * 0.65
                    extra[k] = _clamp(ref * 0.55, spec.min_value, spec.max_value)
                elif k in THERMAL_EXTRA_KEYS or k in LOAD_EXTRA_KEYS or k == "noise":
                    ref = spec.max_threshold if spec.max_threshold is not None else spec.nominal * 1.35
                    extra[k] = _clamp(ref * 1.24, spec.min_value, spec.max_value)

        # Apply Manual Metric Overrides (fixed or offset) to core & extra metrics
        core_values = {
            "temperature": temp,
            "vibration": vib,
            "current": curr,
            "rpm": rpm,
        }
        for key, ov in fault.metric_overrides.items():
            if key in core_values:
                core_values[key] = ov.value if ov.mode == "fixed" else core_values[key] + ov.value
            else:
                if ov.mode == "fixed":
                    extra[key] = _safe_finite(ov.value)
                else:
                    base_val = extra.get(key, extra_specs[key].nominal if key in extra_specs else 0.0)
                    extra[key] = _safe_finite(base_val + ov.value, fallback=base_val)

        # Clamp strictly to ind-ops-mas TelemetryPayload bounds
        temp_final = round(_clamp(core_values["temperature"], *CORE_METRIC_BOUNDS["temperature"]), 2)
        vib_final = round(_clamp(core_values["vibration"], *CORE_METRIC_BOUNDS["vibration"]), 3)
        curr_final = round(_clamp(core_values["current"], *CORE_METRIC_BOUNDS["current"]), 2)
        rpm_final = round(_clamp(core_values["rpm"], *CORE_METRIC_BOUNDS["rpm"]), 1)

        extra_final: dict[str, float] = {}
        for k, v in extra.items():
            spec = extra_specs.get(k)
            prec = spec.precision if spec is not None else 2
            fallback = spec.nominal if spec is not None else 0.0
            safe_val = _safe_finite(float(v), fallback=fallback)
            extra_final[k] = round(safe_val, prec)

        if fault.mode != FaultMode.SENSOR_DRIFT or fault.drift_mode != "freeze":
            self._last_sample = (temp_final, vib_final, curr_final, rpm_final, dict(extra_final))

        health_score, is_anomaly, status_hint = assess_health(
            temperature=temp_final,
            vibration=vib_final,
            current=curr_final,
            rpm=rpm_final,
            extra=extra_final,
            profile=profile,
        )

        return GeneratedTelemetry(
            device_id=config.device_id,
            line_id=config.line_id,
            ts=now,
            temperature=temp_final,
            vibration=vib_final,
            current=curr_final,
            rpm=rpm_final,
            extra=extra_final,
            health_score=health_score,
            is_anomaly=is_anomaly,
            status_hint=status_hint,
        )


__all__ = [
    "DeviceTelemetryGenerator",
    "GeneratedTelemetry",
    "assess_health",
]
