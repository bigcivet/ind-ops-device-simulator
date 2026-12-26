"""Shared fixtures and fake transports for deterministic testing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakePublishInfo:
    rc: int = 0
    waited: bool = False

    def wait_for_publish(self, timeout: float | None = None) -> None:  # noqa: ARG002
        self.waited = True


@dataclass
class FakeMqttClient:
    """In-memory mock paho-mqtt client recording connections, auth, TLS, publishes, and disconnects."""

    client_id: str
    connected: bool = False
    loop_running: bool = False
    disconnected_count: int = 0
    connect_calls: list[tuple[str, int, int]] = field(default_factory=list)
    auth: tuple[str, str] | None = None
    tls_context: Any = None
    published: list[dict[str, Any]] = field(default_factory=list)
    on_disconnect: Any = None
    fail_next_publish_count: int = 0

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        self.auth = (username, password or "")

    def tls_set_context(self, context: Any = None) -> None:
        self.tls_context = context

    def connect(self, host: str, port: int = 1883, keepalive: int = 60) -> int:
        self.connect_calls.append((host, port, keepalive))
        self.connected = True
        return 0

    def loop_start(self) -> None:
        self.loop_running = True

    def loop_stop(self) -> None:
        self.loop_running = False

    def disconnect(self) -> int:
        self.connected = False
        self.disconnected_count += 1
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
        return FakePublishInfo(rc=0)


class FakeMqttRecorder:
    """Factory that creates and tracks all FakeMqttClient instances."""

    def __init__(self, *, fail_first_publish: bool = False) -> None:
        self.clients: list[FakeMqttClient] = []
        self._fail_first_publish = fail_first_publish

    def __call__(self, client_id: str) -> FakeMqttClient:
        client = FakeMqttClient(client_id=client_id)
        if self._fail_first_publish and not self.clients:
            client.fail_next_publish_count = 1
        self.clients.append(client)
        return client
