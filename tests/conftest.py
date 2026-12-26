"""Shared fixtures and fake transports for deterministic testing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakePublishInfo:
    rc: int = 0
    published: bool = True
    waited: bool = False

    def wait_for_publish(self, timeout: float | None = None) -> None:  # noqa: ARG002
        self.waited = True

    def is_published(self) -> bool:
        return self.published


@dataclass
class FakeMqttClient:
    """In-memory mock paho-mqtt client supporting CONNACK callbacks, is_published, and call order."""

    client_id: str
    connack_rc: Any = 0
    trigger_on_connect: bool = True
    publish_acknowledged: bool = True
    connected: bool = False
    loop_running: bool = False
    disconnected_count: int = 0
    connect_timeout: float = 5.0
    connect_calls: list[tuple[str, int, int]] = field(default_factory=list)
    lifecycle_events: list[str] = field(default_factory=list)
    auth: tuple[str, str] | None = None
    tls_context: Any = None
    published: list[dict[str, Any]] = field(default_factory=list)
    on_connect: Any = None
    on_disconnect: Any = None
    fail_next_publish_count: int = 0

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        self.auth = (username, password or "")

    def tls_set_context(self, context: Any = None) -> None:
        self.tls_context = context

    def connect(self, host: str, port: int = 1883, keepalive: int = 60) -> int:
        self.connect_calls.append((host, port, keepalive))
        self.lifecycle_events.append("connect")
        return 0

    def loop_start(self) -> None:
        self.loop_running = True
        self.lifecycle_events.append("loop_start")
        if self.trigger_on_connect and callable(self.on_connect):
            if self.connack_rc == 0 or (
                hasattr(self.connack_rc, "is_failure") and not self.connack_rc.is_failure
            ):
                self.connected = True
            self.on_connect(self, None, None, self.connack_rc, None)

    def loop_stop(self) -> None:
        self.loop_running = False
        self.lifecycle_events.append("loop_stop")

    def disconnect(self) -> int:
        self.connected = False
        self.disconnected_count += 1
        self.lifecycle_events.append("disconnect")
        return 0

    def publish(
        self,
        topic: str,
        payload: str,
        qos: int = 0,
        retain: bool = False,
    ) -> FakePublishInfo:
        if self.fail_next_publish_count > 0:
            self.fail_next_publish_count -= 1
            self.connected = False
            raise ConnectionError("Simulated transient broker disconnect")
        self.published.append(
            {
                "topic": topic,
                "payload": payload,
                "qos": qos,
                "retain": retain,
            }
        )
        return FakePublishInfo(rc=0, published=self.publish_acknowledged)


class FakeMqttRecorder:
    """Factory that creates and tracks all FakeMqttClient instances."""

    def __init__(
        self,
        *,
        fail_first_publish: bool = False,
        connack_rc: Any = 0,
        trigger_on_connect: bool = True,
        publish_acknowledged: bool = True,
    ) -> None:
        self.clients: list[FakeMqttClient] = []
        self._fail_first_publish = fail_first_publish
        self._connack_rc = connack_rc
        self._trigger_on_connect = trigger_on_connect
        self._publish_acknowledged = publish_acknowledged

    def __call__(self, client_id: str) -> FakeMqttClient:
        client = FakeMqttClient(
            client_id=client_id,
            connack_rc=self._connack_rc,
            trigger_on_connect=self._trigger_on_connect,
            publish_acknowledged=self._publish_acknowledged,
        )
        if self._fail_first_publish and not self.clients:
            client.fail_next_publish_count = 1
        self.clients.append(client)
        return client
