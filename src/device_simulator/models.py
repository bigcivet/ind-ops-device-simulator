"""Pydantic v2 contracts, protocol validation, fault models, and secret redaction."""

from __future__ import annotations

import math
import re
import urllib.parse
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Aligned strictly with ind-ops-mas contracts
DEVICE_ID_PATTERN: Final[str] = r"^[a-z0-9][a-z0-9_-]{1,63}$"
LINE_ID_PATTERN: Final[str] = r"^[a-z0-9][a-z0-9_-]{1,31}$"
SIM_ID_PATTERN: Final[str] = r"^[a-z0-9][a-z0-9_-]{1,63}$"
MQTT_TOPIC_PATTERN: Final[str] = r"^[a-zA-Z0-9/_.-]{1,256}$"
METRIC_KEY_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{1,47}$"

_METRIC_KEY_RE: Final[re.Pattern[str]] = re.compile(METRIC_KEY_PATTERN)
_HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9-]+$")

MAX_HTTP_TOKEN_LENGTH: Final[int] = 512
MAX_HTTP_HEADERS_COUNT: Final[int] = 32
MAX_HTTP_HEADER_KEY_LENGTH: Final[int] = 128
MAX_HTTP_HEADER_VALUE_LENGTH: Final[int] = 2048

BUILTIN_METRIC_KEYS: Final[tuple[str, ...]] = (
    "temperature",
    "vibration",
    "current",
    "rpm",
)

FORBIDDEN_METRIC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "__proto__",
        "constructor",
        "prototype",
        "tostring",
        "valueof",
        "hasownproperty",
        "device_id",
        "line_id",
        "ts",
        "timestamp",
        "health_score",
        "is_anomaly",
        "status_hint",
        "extra",
    }
)

SENSITIVE_HEADER_EXACT: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-device-token",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)

SENSITIVE_HEADER_KEYWORDS: Final[tuple[str, ...]] = (
    "token",
    "secret",
    "key",
    "password",
    "passwd",
    "auth",
    "credential",
    "cookie",
)

# Physical clamping limits aligned with ind-ops-mas TelemetryPayload / HttpTelemetryIngestRequest
CORE_METRIC_BOUNDS: Final[dict[str, tuple[float, float]]] = {
    "temperature": (-40.0, 250.0),
    "vibration": (0.0, 100.0),
    "current": (0.0, 500.0),
    "rpm": (0.0, 30000.0),
}

ProtocolType = Literal["http", "mqtt"]
FaultSeverity = Literal["warning", "critical"]
DriftMode = Literal["drift", "freeze"]
OverrideMode = Literal["fixed", "offset"]
DeviceRunState = Literal["stopped", "running", "faulted", "offline", "error"]
LogLevel = Literal["info", "ok", "warn", "dropped", "offline", "error"]


class FaultMode(str, Enum):
    """Supported manual fault injection modes."""

    NORMAL = "normal"
    OVERHEAT_RAMP = "overheat_ramp"
    OVERHEAT_SPIKE = "overheat_spike"
    HIGH_VIBRATION = "high_vibration"
    OVERCURRENT = "overcurrent"
    PRESSURE_DROP = "pressure_drop"
    SENSOR_DRIFT = "sensor_drift"
    PACKET_LOSS = "packet_loss"
    OFFLINE = "offline"
    COMPOUND_CRITICAL = "compound_critical"


FAULT_MODE_META: Final[dict[str, dict[str, str]]] = {
    FaultMode.NORMAL.value: {
        "label": "正常稳态",
        "short": "正常",
        "description": "自然工况微小波动，指标处于安全区间",
    },
    FaultMode.OVERHEAT_RAMP.value: {
        "label": "过温缓升 / 冷却失效",
        "short": "过温缓升",
        "description": "温度随上报步数持续攀升并伴随冷却指标恶化",
    },
    FaultMode.OVERHEAT_SPIKE.value: {
        "label": "瞬时高温骤升",
        "short": "高温骤升",
        "description": "温度立即跃升至高危越限区间",
    },
    FaultMode.HIGH_VIBRATION.value: {
        "label": "轴承强振 / 动平衡失调",
        "short": "轴承强振",
        "description": "振动烈度急剧升高并伴随轻度温升与噪声增大",
    },
    FaultMode.OVERCURRENT.value: {
        "label": "电机过流 / 机械卡阻",
        "short": "电机过流",
        "description": "运行电流飙升、负载上升并伴随转速轻度下沉",
    },
    FaultMode.PRESSURE_DROP.value: {
        "label": "液压/油压骤降 / 泄漏",
        "short": "压力骤降",
        "description": "油压/气压/流量等压力类专属指标快速跌落",
    },
    FaultMode.SENSOR_DRIFT.value: {
        "label": "传感器漂移 / 定值卡死",
        "short": "传感漂移",
        "description": "支持持续线性漂移或数值定值冻结两种模式",
    },
    FaultMode.PACKET_LOSS.value: {
        "label": "间歇丢包 / 通信抖动",
        "short": "间歇丢包",
        "description": "按配置丢包率随机丢弃上报帧并记录丢包计数",
    },
    FaultMode.OFFLINE.value: {
        "label": "设备离线断连",
        "short": "离线断连",
        "description": "MQTT 主动发布离线状态并断连触发 comm_loss；HTTP 暂停遥测上报",
    },
    FaultMode.COMPOUND_CRITICAL.value: {
        "label": "复合高危故障",
        "short": "复合高危",
        "description": "高温 + 强振 + 过流联动越限，一键触发多智能体深度诊断",
    },
}


def utc_now() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def is_sensitive_header_name(name: str) -> bool:
    """Unified predicate identifying HTTP headers that may carry credentials or tokens."""
    lower = name.strip().lower()
    if not lower:
        return False
    if lower in SENSITIVE_HEADER_EXACT:
        return True
    return any(kw in lower for kw in SENSITIVE_HEADER_KEYWORDS)


def mask_secret(secret: str | None) -> str:
    """Return a non-reversible masked preview of a secret token."""
    if not secret:
        return ""
    length = len(secret)
    if length <= 6:
        return "•" * max(4, length)
    if length <= 12:
        return f"{secret[:2]}••••{secret[-2:]}"
    return f"{secret[:4]}••••{secret[-4:]}"


def sanitize_headers_for_export(headers: dict[str, str]) -> dict[str, str]:
    """Strip all sensitive HTTP headers before exporting templates or cloning devices."""
    return {
        key: val
        for key, val in headers.items()
        if not is_sensitive_header_name(key)
    }


def validate_http_token(value: Any) -> str:
    """Strictly validate an HTTP token before whitespace stripping (reject CR/LF/control/non-ASCII)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("http_token must be a string.")
    if len(value) > MAX_HTTP_TOKEN_LENGTH:
        raise ValueError(f"http_token exceeds maximum length ({MAX_HTTP_TOKEN_LENGTH}).")
    for ch in value:
        code = ord(ch)
        if ch in ("\r", "\n") or code < 32 or code >= 127:
            raise ValueError(
                "http_token must contain printable ASCII characters only (no CR, LF, or control characters)."
            )
    return value.strip()


def validate_http_url(url: str, *, allow_empty: bool = False) -> str:
    """Strictly validate an HTTP(S) endpoint URL."""
    cleaned = url.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("http_ingest_url must be a non-empty http:// or https:// URL.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("URL must not contain whitespace or control characters.")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(
            f"Unsupported URL scheme {parsed.scheme!r}; only 'http://' and 'https://' are allowed."
        )
    if not parsed.hostname:
        raise ValueError("HTTP URL must contain a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("HTTP URL must not embed credentials; use the dedicated token field.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("HTTP URL contains an invalid port.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("HTTP URL port must be in 1..65535.")
    return cleaned


def validate_mqtt_topic(topic: str, *, allow_empty: bool = False) -> str:
    """Validate an MQTT topic string against wildcards and ind-ops-mas pattern."""
    cleaned = topic.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("MQTT topic must not be empty.")
    if "+" in cleaned or "#" in cleaned:
        raise ValueError("MQTT topic must not contain wildcards '+' or '#'.")
    if not re.fullmatch(MQTT_TOPIC_PATTERN, cleaned):
        raise ValueError(f"MQTT topic {cleaned!r} does not match {MQTT_TOPIC_PATTERN}.")
    return cleaned


def default_mqtt_topic(line_id: str, device_id: str, *, canonical: bool = False) -> str:
    """Build an ind-ops-mas compatible default MQTT telemetry topic."""
    if canonical:
        return f"factory/{line_id}/device/{device_id}/telemetry"
    return f"factory/{line_id}/{device_id}/telemetry"


def derive_mqtt_status_topic(telemetry_topic: str, line_id: str, device_id: str) -> str:
    """Derive the ind-ops-mas MQTT status channel topic matching the device's telemetry topic."""
    cleaned = telemetry_topic.strip()
    if cleaned.endswith("/telemetry"):
        candidate = f"{cleaned[:-len('/telemetry')]}/status"
        if re.fullmatch(MQTT_TOPIC_PATTERN, candidate) and "+" not in candidate and "#" not in candidate:
            return candidate
    return f"factory/{line_id}/device/{device_id}/status"


def _validate_finite_float(value: Any, *, field_name: str = "value") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite number, not boolean.")
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be a finite number.") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be a finite number.")
    return num


def _validate_header_map(raw: Any, *, allow_mask_bullet: bool = False) -> dict[str, str]:
    """Validate HTTP headers before stripping (reject CR/LF, control chars, non-ASCII, excess size)."""
    if not isinstance(raw, dict):
        raise ValueError("http_headers must be a JSON object mapping header names to strings.")
    if len(raw) > MAX_HTTP_HEADERS_COUNT:
        raise ValueError(f"http_headers cannot contain more than {MAX_HTTP_HEADERS_COUNT} entries.")
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in raw.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise ValueError("HTTP header names and values must be strings.")
        for ch in raw_k:
            code = ord(ch)
            if ch in ("\r", "\n") or code < 32 or code >= 127:
                raise ValueError(f"Invalid control or non-ASCII character in HTTP header name: {raw_k!r}.")
        for ch in raw_v:
            code = ord(ch)
            if allow_mask_bullet and ch == "•" and is_sensitive_header_name(raw_k):
                continue
            if ch in ("\r", "\n") or code < 32 or code >= 127:
                raise ValueError(
                    f"Invalid control or non-ASCII character in HTTP header value for {raw_k!r}."
                )
        key = raw_k.strip()
        val = raw_v.strip()
        if not key or len(key) > MAX_HTTP_HEADER_KEY_LENGTH or not _HEADER_NAME_RE.fullmatch(key):
            raise ValueError(f"Invalid HTTP header name: {raw_k!r}.")
        if len(val) > MAX_HTTP_HEADER_VALUE_LENGTH:
            raise ValueError(
                f"HTTP header value for {key!r} exceeds maximum length ({MAX_HTTP_HEADER_VALUE_LENGTH})."
            )
        cleaned[key] = val
    return cleaned


class ExtraMetricSpec(BaseModel):
    """Dual-track device-specific extension metric specification."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

    key: str = Field(min_length=2, max_length=48)
    label: str = Field(min_length=1, max_length=64)
    unit: str = Field(default="", max_length=24)
    nominal: float = 0.0
    std: float = Field(default=0.2, ge=0.0, le=10000.0)
    min_value: float | None = None
    max_value: float | None = None
    min_threshold: float | None = None
    max_threshold: float | None = None
    precision: int = Field(default=2, ge=0, le=3)

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        if "\x00" in value or not _METRIC_KEY_RE.fullmatch(value):
            raise ValueError(f"Metric key {value!r} must match {METRIC_KEY_PATTERN}.")
        if value.lower() in FORBIDDEN_METRIC_KEYS or value in BUILTIN_METRIC_KEYS:
            raise ValueError(f"Metric key {value!r} is reserved or conflicts with a core metric.")
        return value

    @model_validator(mode="after")
    def _check_ranges(self) -> ExtraMetricSpec:
        if self.min_value is not None and self.max_value is not None and self.min_value >= self.max_value:
            raise ValueError("min_value must be strictly less than max_value.")
        if (
            self.min_threshold is not None
            and self.max_threshold is not None
            and self.min_threshold >= self.max_threshold
        ):
            raise ValueError("min_threshold must be strictly less than max_threshold.")
        return self


class MetricOverride(BaseModel):
    """Manual override for any core or extension metric."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    mode: OverrideMode = "fixed"
    value: float

    @field_validator("value", mode="before")
    @classmethod
    def _check_value(cls, value: Any) -> float:
        return _validate_finite_float(value, field_name="override value")


class FaultConfig(BaseModel):
    """Active fault injection configuration for a simulated device."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    mode: FaultMode = FaultMode.NORMAL
    severity: FaultSeverity = "critical"
    intensity: float = Field(default=1.0, ge=0.5, le=3.0)
    packet_loss_rate: float = Field(default=0.45, ge=0.05, le=0.95)
    drift_mode: DriftMode = "drift"
    auto_recover_seconds: float = Field(default=0.0, ge=0.0, le=86400.0)
    fault_started_at: datetime | None = None
    recover_at: datetime | None = None
    metric_overrides: dict[str, MetricOverride] = Field(default_factory=dict)

    @field_validator("metric_overrides")
    @classmethod
    def _validate_override_keys(cls, value: dict[str, MetricOverride]) -> dict[str, MetricOverride]:
        validated: dict[str, MetricOverride] = {}
        for key, ov in value.items():
            cleaned = key.strip()
            if cleaned not in BUILTIN_METRIC_KEYS and (
                not _METRIC_KEY_RE.fullmatch(cleaned) or cleaned.lower() in FORBIDDEN_METRIC_KEYS
            ):
                raise ValueError(f"Invalid override metric key: {key!r}.")
            validated[cleaned] = ov
        return validated


class TelemetryProfile(BaseModel):
    """Nominal physical operating profile and alert thresholds aligned with ind-ops-mas."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    nominal_temp: float = Field(default=58.0, ge=-40.0, le=250.0)
    nominal_vibration: float = Field(default=3.2, ge=0.0, le=100.0)
    nominal_current: float = Field(default=26.5, ge=0.0, le=500.0)
    nominal_rpm: float = Field(default=3000.0, ge=0.0, le=30000.0)

    temp_std: float = Field(default=1.0, ge=0.0, le=50.0)
    vibration_std: float = Field(default=0.22, ge=0.0, le=20.0)
    current_std: float = Field(default=0.9, ge=0.0, le=50.0)
    rpm_std: float = Field(default=22.0, ge=0.0, le=2000.0)

    temp_threshold: float = Field(default=75.0, gt=0.0, le=250.0)
    vibration_threshold: float = Field(default=6.0, gt=0.0, le=100.0)
    current_threshold: float = Field(default=38.0, gt=0.0, le=500.0)
    rpm_min_threshold: float | None = Field(default=None, ge=0.0, le=30000.0)
    rpm_max_threshold: float | None = Field(default=None, gt=0.0, le=30000.0)

    extra_metrics: list[ExtraMetricSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_rpm_and_unique_extras(self) -> TelemetryProfile:
        if (
            self.rpm_min_threshold is not None
            and self.rpm_max_threshold is not None
            and self.rpm_min_threshold >= self.rpm_max_threshold
        ):
            raise ValueError("rpm_min_threshold must be strictly less than rpm_max_threshold.")
        seen: set[str] = set()
        for spec in self.extra_metrics:
            if spec.key in seen:
                raise ValueError(f"Duplicate extra metric key: {spec.key!r}.")
            seen.add(spec.key)
        return self


class HttpTransportConfig(BaseModel):
    """Stored HTTP transport configuration (contains token internally)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    ingest_url: str = ""
    token: str = Field(default="", max_length=MAX_HTTP_TOKEN_LENGTH)
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=5.0, ge=0.5, le=30.0)

    @field_validator("ingest_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_http_url(value, allow_empty=True)

    @field_validator("token", mode="before")
    @classmethod
    def _check_token(cls, value: Any) -> str:
        return validate_http_token(value)

    @field_validator("headers", mode="before")
    @classmethod
    def _check_headers(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        return _validate_header_map(value)


class MqttTransportConfig(BaseModel):
    """Stored MQTT transport configuration (contains password internally)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    broker_host: str = Field(default="127.0.0.1", min_length=1, max_length=253)
    broker_port: int = Field(default=1883, ge=1, le=65535)
    topic: str = ""
    qos: Literal[0, 1, 2] = 1
    retain: bool = False
    client_id: str = Field(default="", max_length=128)
    use_tls: bool = False
    tls_insecure: bool = False
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)
    keepalive: int = Field(default=30, ge=5, le=300)

    @field_validator("broker_host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
            raise ValueError("Invalid MQTT broker_host.")
        return cleaned

    @field_validator("topic")
    @classmethod
    def _check_topic(cls, value: str) -> str:
        return validate_mqtt_topic(value, allow_empty=True)


class DeviceConfig(BaseModel):
    """Complete persisted configuration of a single simulated industrial device."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(pattern=SIM_ID_PATTERN)
    device_id: str = Field(pattern=DEVICE_ID_PATTERN)
    name: str = Field(min_length=1, max_length=128)
    line_id: str = Field(default="line-a", pattern=LINE_ID_PATTERN)
    device_type: str = Field(default="cnc_machine", min_length=1, max_length=64)
    description: str = Field(default="", max_length=400)
    protocol: ProtocolType = "http"
    interval_seconds: float = Field(default=2.0, ge=0.5, le=60.0)
    http: HttpTransportConfig = Field(default_factory=HttpTransportConfig)
    mqtt: MqttTransportConfig = Field(default_factory=MqttTransportConfig)
    profile: TelemetryProfile = Field(default_factory=TelemetryProfile)
    fault: FaultConfig = Field(default_factory=FaultConfig)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _ensure_protocol_defaults(self) -> DeviceConfig:
        if not self.mqtt.topic:
            self.mqtt.topic = default_mqtt_topic(self.line_id, self.device_id)
        if not self.mqtt.client_id:
            self.mqtt.client_id = f"sim-{self.device_id}"
        if self.protocol == "http":
            if not self.http.ingest_url:
                self.http.ingest_url = f"http://127.0.0.1:8000/api/ingest/http/{self.device_id}"
            validate_http_url(self.http.ingest_url, allow_empty=False)
        else:
            validate_mqtt_topic(self.mqtt.topic, allow_empty=False)
        return self

    def to_sanitized_template(self) -> dict[str, Any]:
        """Export a secret-free dictionary suitable for JSON template sharing."""
        data = self.model_dump(mode="json")
        data["http"]["token"] = ""
        data["http"]["headers"] = sanitize_headers_for_export(self.http.headers)
        data["mqtt"]["password"] = ""
        return data


class HttpTransportPublicView(BaseModel):
    """Secret-safe HTTP transport representation for API responses."""

    model_config = ConfigDict(extra="forbid")

    ingest_url: str
    has_http_token: bool
    http_token_masked: str
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float


class MqttTransportPublicView(BaseModel):
    """Secret-safe MQTT transport representation for API responses."""

    model_config = ConfigDict(extra="forbid")

    broker_host: str
    broker_port: int
    topic: str
    qos: Literal[0, 1, 2]
    retain: bool
    client_id: str
    use_tls: bool
    tls_insecure: bool
    username: str
    has_mqtt_password: bool
    keepalive: int


class DeviceRuntimeSnapshot(BaseModel):
    """Live telemetry, transport counters, and health snapshot for a simulated device."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    running: bool = False
    state: DeviceRunState = "stopped"
    mqtt_connected: bool = False
    step_count: int = 0
    sent_count: int = 0
    failed_count: int = 0
    dropped_count: int = 0
    last_latency_ms: float | None = None
    last_status_code: int | None = None
    last_sent_at: datetime | None = None
    last_response_summary: str = ""
    last_error: str | None = None
    latest_metrics: dict[str, float] = Field(default_factory=dict)
    latest_extra_metrics: dict[str, float] = Field(default_factory=dict)
    latest_health_score: float | None = None
    latest_is_anomaly: bool = False
    last_payload: dict[str, Any] | None = None


class DevicePublicView(BaseModel):
    """Public API view combining config (secret-masked) and live runtime state."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str
    device_id: str
    name: str
    line_id: str
    device_type: str
    description: str
    protocol: ProtocolType
    interval_seconds: float
    http: HttpTransportPublicView
    mqtt: MqttTransportPublicView
    profile: TelemetryProfile
    fault: FaultConfig
    runtime: DeviceRuntimeSnapshot
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_config_and_runtime(
        cls,
        config: DeviceConfig,
        runtime: DeviceRuntimeSnapshot,
        *,
        fault_override: FaultConfig | None = None,
    ) -> DevicePublicView:
        masked_headers = {
            k: (mask_secret(v) if is_sensitive_header_name(k) else v)
            for k, v in config.http.headers.items()
        }
        return cls(
            id=config.id,
            device_id=config.device_id,
            name=config.name,
            line_id=config.line_id,
            device_type=config.device_type,
            description=config.description,
            protocol=config.protocol,
            interval_seconds=config.interval_seconds,
            http=HttpTransportPublicView(
                ingest_url=config.http.ingest_url,
                has_http_token=bool(config.http.token),
                http_token_masked=mask_secret(config.http.token),
                headers=masked_headers,
                timeout_seconds=config.http.timeout_seconds,
            ),
            mqtt=MqttTransportPublicView(
                broker_host=config.mqtt.broker_host,
                broker_port=config.mqtt.broker_port,
                topic=config.mqtt.topic,
                qos=config.mqtt.qos,
                retain=config.mqtt.retain,
                client_id=config.mqtt.client_id,
                use_tls=config.mqtt.use_tls,
                tls_insecure=config.mqtt.tls_insecure,
                username=config.mqtt.username,
                has_mqtt_password=bool(config.mqtt.password),
                keepalive=config.mqtt.keepalive,
            ),
            profile=config.profile,
            fault=fault_override if fault_override is not None else config.fault,
            runtime=runtime,
            created_at=config.created_at,
            updated_at=config.updated_at,
        )


class LogEntry(BaseModel):
    """Single secret-free telemetry transmission or lifecycle log record."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    seq: int
    ts: datetime = Field(default_factory=utc_now)
    sim_id: str
    device_id: str
    device_name: str
    protocol: ProtocolType
    level: LogLevel
    event: str
    status_code: int | None = None
    latency_ms: float | None = None
    summary: str
    payload_preview: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# API Request / Response Contracts
# ---------------------------------------------------------------------------


class DeviceCreateRequest(BaseModel):
    """Payload for ``POST /api/devices``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

    id: str | None = Field(default=None, pattern=SIM_ID_PATTERN)
    device_id: str = Field(pattern=DEVICE_ID_PATTERN)
    name: str = Field(min_length=1, max_length=128)
    line_id: str = Field(default="line-a", pattern=LINE_ID_PATTERN)
    device_type: str = Field(default="cnc_machine", min_length=1, max_length=64)
    description: str = Field(default="", max_length=400)
    protocol: ProtocolType = "http"
    interval_seconds: float = Field(default=2.0, ge=0.5, le=60.0)

    http_ingest_url: str = ""
    http_token: str = Field(default="", max_length=MAX_HTTP_TOKEN_LENGTH)
    http_headers: dict[str, str] = Field(default_factory=dict)
    http_timeout_seconds: float = Field(default=5.0, ge=0.5, le=30.0)

    mqtt_broker_host: str = Field(default="127.0.0.1", min_length=1, max_length=253)
    mqtt_broker_port: int = Field(default=1883, ge=1, le=65535)
    mqtt_topic: str = ""
    mqtt_qos: Literal[0, 1, 2] = 1
    mqtt_retain: bool = False
    mqtt_client_id: str = Field(default="", max_length=128)
    mqtt_use_tls: bool = False
    mqtt_tls_insecure: bool = False
    mqtt_username: str = Field(default="", max_length=128)
    mqtt_password: str = Field(default="", max_length=256)
    mqtt_keepalive: int = Field(default=30, ge=5, le=300)

    profile: TelemetryProfile | None = None

    @field_validator("http_ingest_url")
    @classmethod
    def _check_http_url(cls, value: str) -> str:
        return validate_http_url(value, allow_empty=True)

    @field_validator("http_token", mode="before")
    @classmethod
    def _check_http_token(cls, value: Any) -> str:
        return validate_http_token(value)

    @field_validator("http_headers", mode="before")
    @classmethod
    def _check_http_headers(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        return _validate_header_map(value)

    @field_validator("mqtt_topic")
    @classmethod
    def _check_topic(cls, value: str) -> str:
        return validate_mqtt_topic(value, allow_empty=True)


class DeviceUpdateRequest(BaseModel):
    """Payload for ``PATCH /api/devices/{sim_id}``.

    Secret preservation rule:
    - Omitting ``http_token`` or sending ``""`` keeps the existing token unless ``clear_http_token=True``.
    - Omitting ``mqtt_password`` or sending ``""`` keeps the existing password unless ``clear_mqtt_password=True``.
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

    device_id: str | None = Field(default=None, pattern=DEVICE_ID_PATTERN)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    line_id: str | None = Field(default=None, pattern=LINE_ID_PATTERN)
    device_type: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=400)
    protocol: ProtocolType | None = None
    interval_seconds: float | None = Field(default=None, ge=0.5, le=60.0)

    http_ingest_url: str | None = None
    http_token: str | None = Field(default=None, max_length=MAX_HTTP_TOKEN_LENGTH)
    clear_http_token: bool = False
    http_headers: dict[str, str] | None = None
    http_timeout_seconds: float | None = Field(default=None, ge=0.5, le=30.0)

    mqtt_broker_host: str | None = Field(default=None, min_length=1, max_length=253)
    mqtt_broker_port: int | None = Field(default=None, ge=1, le=65535)
    mqtt_topic: str | None = None
    mqtt_qos: Literal[0, 1, 2] | None = None
    mqtt_retain: bool | None = None
    mqtt_client_id: str | None = Field(default=None, max_length=128)
    mqtt_use_tls: bool | None = None
    mqtt_tls_insecure: bool | None = None
    mqtt_username: str | None = Field(default=None, max_length=128)
    mqtt_password: str | None = Field(default=None, max_length=256)
    clear_mqtt_password: bool = False
    mqtt_keepalive: int | None = Field(default=None, ge=5, le=300)

    profile: TelemetryProfile | None = None

    @field_validator("http_ingest_url")
    @classmethod
    def _check_http_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_http_url(value, allow_empty=True)

    @field_validator("http_token", mode="before")
    @classmethod
    def _check_http_token(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_http_token(value)

    @field_validator("http_headers", mode="before")
    @classmethod
    def _check_http_headers(cls, value: Any) -> dict[str, str] | None:
        if value is None:
            return None
        return _validate_header_map(value, allow_mask_bullet=True)

    @field_validator("mqtt_topic")
    @classmethod
    def _check_topic(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_mqtt_topic(value, allow_empty=True)


class FaultUpdateRequest(BaseModel):
    """Payload for ``POST /api/devices/{sim_id}/fault``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    mode: FaultMode | None = None
    severity: FaultSeverity | None = None
    intensity: float | None = Field(default=None, ge=0.5, le=3.0)
    packet_loss_rate: float | None = Field(default=None, ge=0.05, le=0.95)
    drift_mode: DriftMode | None = None
    auto_recover_seconds: float | None = Field(default=None, ge=0.0, le=86400.0)
    metric_overrides: dict[str, MetricOverride] | None = None
    clear_metric_overrides: bool = False

    @field_validator("metric_overrides")
    @classmethod
    def _check_override_keys(
        cls,
        value: dict[str, MetricOverride] | None,
    ) -> dict[str, MetricOverride] | None:
        if value is None:
            return None
        validated: dict[str, MetricOverride] = {}
        for key, ov in value.items():
            cleaned = key.strip()
            if cleaned not in BUILTIN_METRIC_KEYS and (
                not _METRIC_KEY_RE.fullmatch(cleaned) or cleaned.lower() in FORBIDDEN_METRIC_KEYS
            ):
                raise ValueError(f"Invalid override metric key: {key!r}.")
            validated[cleaned] = ov
        return validated


class CloneDeviceRequest(BaseModel):
    """Optional overrides when cloning an existing device."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    device_id: str | None = Field(default=None, pattern=DEVICE_ID_PATTERN)
    name: str | None = Field(default=None, min_length=1, max_length=128)


class QuickPairRequest(BaseModel):
    """Raw pasted pairing snippet from ind-ops-mas."""

    model_config = ConfigDict(extra="forbid")

    raw_text: str = Field(min_length=1, max_length=20000)


class QuickPairResponse(BaseModel):
    """Parsed connection fields extracted from raw pairing text."""

    model_config = ConfigDict(extra="forbid")

    detected_format: str
    protocol: ProtocolType | None = None
    device_id: str | None = None
    line_id: str | None = None
    http_ingest_url: str | None = None
    http_token: str | None = None
    mqtt_broker_host: str | None = None
    mqtt_broker_port: int | None = None
    mqtt_topic: str | None = None
    mqtt_use_tls: bool | None = None
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    fields_found: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class FleetImportRequest(BaseModel):
    """Payload for ``POST /api/fleet/import``."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["merge", "replace"] = "merge"
    devices: list[dict[str, Any]] = Field(default_factory=list)


class FleetSummary(BaseModel):
    """Top-level fleet health & traffic counters."""

    model_config = ConfigDict(extra="forbid")

    total_devices: int
    running_devices: int
    faulted_devices: int
    offline_devices: int
    http_devices: int
    mqtt_devices: int
    total_sent: int
    total_failed: int
    total_dropped: int


class FleetListResponse(BaseModel):
    """Response for ``GET /api/devices``."""

    model_config = ConfigDict(extra="forbid")

    summary: FleetSummary
    devices: list[DevicePublicView]


class LogListResponse(BaseModel):
    """Response for ``GET /api/logs``."""

    model_config = ConfigDict(extra="forbid")

    total: int
    logs: list[LogEntry]


class SendOnceResponse(BaseModel):
    """Response for ``POST /api/devices/{sim_id}/send-once``."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    outcome: Literal["sent", "dropped", "offline", "error"]
    status_code: int | None = None
    latency_ms: float | None = None
    summary: str
    payload: dict[str, Any] | None = None
    device: DevicePublicView


class BatchActionResponse(BaseModel):
    """Response for batch start/stop/reset actions."""

    model_config = ConfigDict(extra="forbid")

    ok: bool = True
    affected: int
    summary: FleetSummary


__all__ = [
    "BUILTIN_METRIC_KEYS",
    "CORE_METRIC_BOUNDS",
    "DEVICE_ID_PATTERN",
    "FAULT_MODE_META",
    "FORBIDDEN_METRIC_KEYS",
    "LINE_ID_PATTERN",
    "MAX_HTTP_HEADERS_COUNT",
    "MAX_HTTP_HEADER_KEY_LENGTH",
    "MAX_HTTP_HEADER_VALUE_LENGTH",
    "MAX_HTTP_TOKEN_LENGTH",
    "METRIC_KEY_PATTERN",
    "MQTT_TOPIC_PATTERN",
    "SENSITIVE_HEADER_EXACT",
    "SENSITIVE_HEADER_KEYWORDS",
    "SIM_ID_PATTERN",
    "BatchActionResponse",
    "CloneDeviceRequest",
    "DeviceConfig",
    "DeviceCreateRequest",
    "DevicePublicView",
    "DeviceRunState",
    "DeviceRuntimeSnapshot",
    "DeviceUpdateRequest",
    "DriftMode",
    "ExtraMetricSpec",
    "FaultConfig",
    "FaultMode",
    "FaultSeverity",
    "FaultUpdateRequest",
    "FleetImportRequest",
    "FleetListResponse",
    "FleetSummary",
    "HttpTransportConfig",
    "HttpTransportPublicView",
    "LogEntry",
    "LogLevel",
    "LogListResponse",
    "MetricOverride",
    "MqttTransportConfig",
    "MqttTransportPublicView",
    "OverrideMode",
    "ProtocolType",
    "QuickPairRequest",
    "QuickPairResponse",
    "SendOnceResponse",
    "TelemetryProfile",
    "default_mqtt_topic",
    "derive_mqtt_status_topic",
    "is_sensitive_header_name",
    "mask_secret",
    "sanitize_headers_for_export",
    "utc_now",
    "validate_http_token",
    "validate_http_url",
    "validate_mqtt_topic",
]
