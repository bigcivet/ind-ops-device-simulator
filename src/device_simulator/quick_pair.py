"""Quick Pair smart parser for ind-ops-mas device connection snippets.

Supports pasting:
- JSON object from ind-ops-mas DeviceConnectionResponse / partial JSON
- curl command copied from ind-ops-mas AssetIngestView
- python urllib snippet copied from ind-ops-mas AssetIngestView
- mosquitto_pub command copied from ind-ops-mas AssetIngestView
- mqtt:// / mqtts:// URI
- Plain text containing HTTP ingest URL, X-Device-Token / Bearer token, MQTT host/port/topic
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import urllib.parse
from typing import Any

from device_simulator.models import (
    DEVICE_ID_PATTERN,
    LINE_ID_PATTERN,
    ProtocolType,
    QuickPairResponse,
    validate_http_url,
    validate_mqtt_topic,
)

_DEVICE_ID_RE = re.compile(DEVICE_ID_PATTERN)
_LINE_ID_RE = re.compile(LINE_ID_PATTERN)
_HTTP_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_MQTT_URI_RE = re.compile(r"mqtts?://[^\s'\"<>]+", re.IGNORECASE)
_HTTP_INGEST_PATH_RE = re.compile(r"/api/ingest/http/([a-z0-9][a-z0-9_-]{1,63})(?:[/?#]|$)")
_HEADER_TOKEN_RE = re.compile(
    r"(?:X-Device-Token|x-device-token)\s*[:=]\s*['\"]?([A-Za-z0-9._~+/=-]{4,256})['\"]?",
)
_PY_TOKEN_RE = re.compile(
    r"['\"]X-Device-Token['\"]\s*:\s*['\"]([^'\"]{4,256})['\"]",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(
    r"Authorization\s*:\s*Bearer\s+([A-Za-z0-9._~+/=-]{4,256})",
    re.IGNORECASE,
)
_TOPIC_LINE_DEV_5_RE = re.compile(
    r"^[a-zA-Z0-9_.-]+/([a-z0-9][a-z0-9_-]{1,31})/device/([a-z0-9][a-z0-9_-]{1,63})/[a-zA-Z0-9_.-]+$"
)
_TOPIC_LINE_DEV_4_RE = re.compile(
    r"^[a-zA-Z0-9_.-]+/([a-z0-9][a-z0-9_-]{1,31})/([a-z0-9][a-z0-9_-]{1,63})/[a-zA-Z0-9_.-]+$"
)
_KV_RE = re.compile(r"^\s*([a-zA-Z0-9_-]+)\s*[:=]\s*(.+?)\s*$")


def _extract_ids_from_topic(topic: str) -> tuple[str | None, str | None]:
    m5 = _TOPIC_LINE_DEV_5_RE.match(topic)
    if m5:
        return m5.group(1), m5.group(2)
    m4 = _TOPIC_LINE_DEV_4_RE.match(topic)
    if m4:
        return m4.group(1), m4.group(2)
    return None, None


def _clean_scalar(val: Any) -> str | None:
    if val is None:
        return None
    text = str(val).strip().strip("'\"")
    return text or None


def _try_parse_json(raw: str) -> dict[str, Any] | None:
    trimmed = raw.strip()
    if not (trimmed.startswith("{") and trimmed.endswith("}")):
        return None
    try:
        parsed = json.loads(trimmed)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_mosquitto_tokens(tokens: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None
        if tok in ("-h", "--host") and nxt:
            out["mqtt_broker_host"] = nxt
            idx += 2
        elif tok in ("-p", "--port") and nxt:
            try:
                port = int(nxt)
                if 1 <= port <= 65535:
                    out["mqtt_broker_port"] = port
            except ValueError:
                pass
            idx += 2
        elif tok in ("-t", "--topic") and nxt:
            out["mqtt_topic"] = nxt
            idx += 2
        elif tok in ("-u", "--username") and nxt:
            out["mqtt_username"] = nxt
            idx += 2
        elif tok in ("-P", "--pw") and nxt:
            out["mqtt_password"] = nxt
            idx += 2
        else:
            idx += 1
    return out


def parse_quick_pair_text(raw_text: str) -> QuickPairResponse:
    """Parse ind-ops-mas pairing snippets into structured simulator connection fields."""
    text = raw_text.strip()
    warnings: list[str] = []

    detected_format = "plain_text"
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

    # 1. JSON payload (DeviceConnectionResponse or DeviceCreatedResponse or custom object)
    parsed_json = _try_parse_json(text)
    if parsed_json is not None:
        detected_format = "json"
        source = parsed_json
        if isinstance(parsed_json.get("connection"), dict):
            merged = dict(parsed_json["connection"])
            if isinstance(parsed_json.get("device"), dict):
                merged.setdefault("device_id", parsed_json["device"].get("device_id"))
                merged.setdefault("line_id", parsed_json["device"].get("line_id"))
                merged.setdefault("protocol", parsed_json["device"].get("protocol"))
            if parsed_json.get("ingest_token"):
                merged.setdefault("ingest_token", parsed_json.get("ingest_token"))
            source = merged

        raw_proto = _clean_scalar(source.get("protocol"))
        if raw_proto and raw_proto.lower() in ("http", "mqtt"):
            protocol = "http" if raw_proto.lower() == "http" else "mqtt"

        cand_dev = _clean_scalar(source.get("device_id"))
        if cand_dev and _DEVICE_ID_RE.fullmatch(cand_dev.lower()):
            device_id = cand_dev.lower()

        cand_line = _clean_scalar(source.get("line_id"))
        if cand_line and _LINE_ID_RE.fullmatch(cand_line.lower()):
            line_id = cand_line.lower()

        cand_url = _clean_scalar(
            source.get("http_ingest_url") or source.get("ingest_url") or source.get("url")
        )
        if cand_url:
            try:
                http_ingest_url = validate_http_url(cand_url)
            except ValueError as exc:
                warnings.append(f"忽略无效 HTTP URL: {exc}")

        cand_tok = _clean_scalar(
            source.get("ingest_token")
            or source.get("http_token")
            or source.get("device_token")
            or source.get("token")
            or source.get("x_device_token")
        )
        if cand_tok:
            http_token = cand_tok

        cand_host = _clean_scalar(source.get("mqtt_host") or source.get("broker_host"))
        if cand_host:
            mqtt_broker_host = cand_host

        raw_port = (
            source.get("mqtt_port")
            if source.get("mqtt_port") is not None
            else source.get("broker_port")
        )
        if raw_port is not None and not isinstance(raw_port, bool):
            try:
                p = int(raw_port)
                if 1 <= p <= 65535:
                    mqtt_broker_port = p
                else:
                    warnings.append("忽略无效 MQTT 端口（需在 1..65535 范围内）。")
            except (TypeError, ValueError):
                warnings.append("忽略无效 MQTT 端口。")

        cand_topic = _clean_scalar(source.get("mqtt_topic") or source.get("topic"))
        if cand_topic:
            try:
                mqtt_topic = validate_mqtt_topic(cand_topic)
            except ValueError as exc:
                warnings.append(f"忽略无效 MQTT Topic: {exc}")

        raw_tls = source.get("mqtt_use_tls") if "mqtt_use_tls" in source else source.get("use_tls")
        if isinstance(raw_tls, bool):
            mqtt_use_tls = raw_tls

        mqtt_username = _clean_scalar(source.get("mqtt_username") or source.get("username"))
        mqtt_password = _clean_scalar(source.get("mqtt_password") or source.get("password"))

    else:
        # 2. mosquitto_pub snippet
        if "mosquitto_pub" in text:
            detected_format = "mosquitto_pub"
            try:
                tokens = shlex.split(text)
            except ValueError:
                tokens = text.split()
            parsed_mq = _parse_mosquitto_tokens(tokens)
            mqtt_broker_host = parsed_mq.get("mqtt_broker_host")
            mqtt_broker_port = parsed_mq.get("mqtt_broker_port")
            if parsed_mq.get("mqtt_topic"):
                try:
                    mqtt_topic = validate_mqtt_topic(parsed_mq["mqtt_topic"])
                except ValueError as exc:
                    warnings.append(f"忽略无效 MQTT Topic: {exc}")
            mqtt_username = parsed_mq.get("mqtt_username")
            mqtt_password = parsed_mq.get("mqtt_password")
            protocol = "mqtt"

        # 3. curl or python HTTP snippet
        elif re.search(r"\bcurl\b", text):
            detected_format = "curl"
            protocol = "http"
        elif "urllib.request" in text or "requests.post" in text or "httpx." in text:
            detected_format = "python_http"
            protocol = "http"

        # Extract mqtt:// / mqtts:// URI if present
        mq_uri_match = _MQTT_URI_RE.search(text)
        if mq_uri_match:
            if detected_format == "plain_text":
                detected_format = "mqtt_uri"
            try:
                parsed_uri = urllib.parse.urlsplit(mq_uri_match.group(0))
            except ValueError as exc:
                parsed_uri = None
                warnings.append(f"忽略无效 MQTT URI: {exc}")

            if parsed_uri is not None:
                is_tls_uri = parsed_uri.scheme.lower() == "mqtts"
                if is_tls_uri:
                    mqtt_use_tls = True
                if parsed_uri.hostname and not mqtt_broker_host:
                    mqtt_broker_host = parsed_uri.hostname
                try:
                    uri_port = parsed_uri.port
                except ValueError:
                    uri_port = None
                    warnings.append("忽略无效 MQTT URI 端口（需在 1..65535 范围内）。")
                if uri_port is not None:
                    if 1 <= uri_port <= 65535 and not mqtt_broker_port:
                        mqtt_broker_port = uri_port
                    elif not (1 <= uri_port <= 65535):
                        warnings.append("忽略无效 MQTT URI 端口（需在 1..65535 范围内）。")
                elif not mqtt_broker_port:
                    mqtt_broker_port = 8883 if is_tls_uri else 1883
                if parsed_uri.username and not mqtt_username:
                    mqtt_username = urllib.parse.unquote(parsed_uri.username)
                if parsed_uri.password and not mqtt_password:
                    mqtt_password = urllib.parse.unquote(parsed_uri.password)
                path_topic = parsed_uri.path.lstrip("/")
                if path_topic and not mqtt_topic:
                    try:
                        mqtt_topic = validate_mqtt_topic(path_topic)
                    except ValueError as exc:
                        warnings.append(f"忽略无效 MQTT Topic: {exc}")
                if protocol is None:
                    protocol = "mqtt"

        # Extract HTTP URL
        http_match = _HTTP_URL_RE.search(text)
        if http_match and not http_ingest_url:
            raw_url = http_match.group(0).rstrip(".,;)")
            try:
                http_ingest_url = validate_http_url(raw_url)
                if protocol is None:
                    protocol = "http"
            except ValueError as exc:
                warnings.append(f"忽略无效 HTTP URL: {exc}")

        # Extract X-Device-Token or Bearer token
        for regex in (_PY_TOKEN_RE, _HEADER_TOKEN_RE, _BEARER_TOKEN_RE):
            tok_match = regex.search(text)
            if tok_match and not http_token:
                http_token = tok_match.group(1).strip()
                break

        # Extract key: value lines
        for line in text.splitlines():
            kv = _KV_RE.match(line)
            if not kv:
                continue
            k = kv.group(1).strip().lower()
            v = kv.group(2).strip().strip("'\"")
            if not v:
                continue
            if k in ("device_id", "device") and not device_id and _DEVICE_ID_RE.fullmatch(v.lower()):
                device_id = v.lower()
            elif k in ("line_id", "line") and not line_id and _LINE_ID_RE.fullmatch(v.lower()):
                line_id = v.lower()
            elif k in ("protocol",) and v.lower() in ("http", "mqtt") and protocol is None:
                protocol = "http" if v.lower() == "http" else "mqtt"
            elif k in ("http_ingest_url", "ingest_url", "url") and not http_ingest_url:
                with contextlib.suppress(ValueError):
                    http_ingest_url = validate_http_url(v)
            elif k in ("ingest_token", "http_token", "x-device-token", "token") and not http_token:
                http_token = v
            elif k in ("mqtt_host", "broker_host", "host") and not mqtt_broker_host:
                mqtt_broker_host = v
            elif k in ("mqtt_port", "broker_port", "port") and mqtt_broker_port is None:
                try:
                    p = int(v)
                    if 1 <= p <= 65535:
                        mqtt_broker_port = p
                    else:
                        warnings.append("忽略无效 MQTT 端口（需在 1..65535 范围内）。")
                except ValueError:
                    warnings.append("忽略无效 MQTT 端口。")
            elif k in ("mqtt_topic", "topic") and not mqtt_topic:
                with contextlib.suppress(ValueError):
                    mqtt_topic = validate_mqtt_topic(v)
            elif k in ("mqtt_use_tls", "use_tls") and mqtt_use_tls is None:
                if v.lower() in ("true", "1", "yes"):
                    mqtt_use_tls = True
                elif v.lower() in ("false", "0", "no"):
                    mqtt_use_tls = False
            elif k in ("mqtt_username", "username") and not mqtt_username:
                mqtt_username = v
            elif k in ("mqtt_password", "password") and not mqtt_password:
                mqtt_password = v

        # Bare factory/... topic detection in free text
        if not mqtt_topic:
            bare_topic = re.search(
                r"\b(factory/[a-z0-9][a-z0-9_-]{1,31}/(?:device/)?[a-z0-9][a-z0-9_-]{1,63}/[a-zA-Z0-9_.-]+)\b",
                text,
            )
            if bare_topic:
                with contextlib.suppress(ValueError):
                    mqtt_topic = validate_mqtt_topic(bare_topic.group(1))

    # Infer device_id from HTTP URL path /api/ingest/http/{device_id}
    if http_ingest_url and not device_id:
        m_dev = _HTTP_INGEST_PATH_RE.search(urllib.parse.urlsplit(http_ingest_url).path)
        if m_dev:
            device_id = m_dev.group(1).lower()

    # Infer line_id and device_id from MQTT topic
    if mqtt_topic:
        t_line, t_dev = _extract_ids_from_topic(mqtt_topic)
        if t_line and not line_id:
            line_id = t_line
        if t_dev and not device_id:
            device_id = t_dev

    # Infer protocol if still undetermined
    if protocol is None:
        if http_ingest_url or http_token:
            protocol = "http"
        elif mqtt_broker_host or mqtt_topic:
            protocol = "mqtt"

    fields_found: list[str] = []
    field_map = {
        "protocol": protocol,
        "device_id": device_id,
        "line_id": line_id,
        "http_ingest_url": http_ingest_url,
        "http_token": http_token,
        "mqtt_broker_host": mqtt_broker_host,
        "mqtt_broker_port": mqtt_broker_port,
        "mqtt_topic": mqtt_topic,
        "mqtt_use_tls": mqtt_use_tls,
        "mqtt_username": mqtt_username,
        "mqtt_password": mqtt_password,
    }
    for name, val in field_map.items():
        if val is not None:
            fields_found.append(name)

    if not fields_found:
        warnings.append(
            "未识别出有效配对字段。请粘贴 ind-ops-mas 的接入凭证 JSON、curl 示例、mosquitto_pub 命令或 HTTP/MQTT URL。"
        )

    return QuickPairResponse(
        detected_format=detected_format,
        protocol=protocol,
        device_id=device_id,
        line_id=line_id,
        http_ingest_url=http_ingest_url,
        http_token=http_token,
        mqtt_broker_host=mqtt_broker_host,
        mqtt_broker_port=mqtt_broker_port,
        mqtt_topic=mqtt_topic,
        mqtt_use_tls=mqtt_use_tls,
        mqtt_username=mqtt_username,
        mqtt_password=mqtt_password,
        fields_found=fields_found,
        warnings=warnings,
    )


__all__ = ["parse_quick_pair_text"]
