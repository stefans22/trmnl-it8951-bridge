"""MQTT client tests with a fake aiomqtt client (no broker in CI)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import aiomqtt
import numpy as np
import pytest

from trmnl_it8951_bridge.config import MqttConfig
from trmnl_it8951_bridge.mailbox import Command
from trmnl_it8951_bridge.mqtt import Mqtt, discovery_payload, state_payload
from trmnl_it8951_bridge.pipeline import Frame

from .conftest import SettingsFactory

BASE = "trmnl-it8951-bridge/trmnl_it8951_bridge"


def status(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "version": "1.0.0",
        "state": "idle",
        "uptime_s": 12,
        "current": {
            "frame_id": 3,
            "source": "push",
            "hash": "abc",
            "received_at": "2026-12-30T10:00:00+00:00",
            "displayed_at": "2026-12-30T10:00:01+00:00",
        },
        "since_full": 2,
        "counters": {"full": 1, "partial": 2},
        "last_update": None,
        "last_error": None,
        "pull": None,
        "config": {"x": 1},
    }
    return {**base, **kw}


def frame(hash_: str) -> Frame:
    px = np.full((4, 4), 15, np.uint8)
    return Frame(1, "push", datetime.now(UTC), px, px, 0, hash_)


# -- pure payloads ------------------------------------------------------------ #


def test_state_payload_ignores_noise() -> None:
    a = state_payload(status())
    b = state_payload(status(uptime_s=999, config={"y": 2}))
    assert a == b
    assert "uptime_s" not in a
    assert a["current"] == {"source": "push", "hash": "abc", "displayed_at": "2026-12-30T10:00:01+00:00"}
    assert a["problem"] is False
    assert state_payload(status(current=None))["current"] is None


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"state": "error"}, True),
        ({"pull": {"last_success": None, "last_error": "x", "consecutive_failures": 2, "url": "u"}}, False),
        ({"pull": {"last_success": None, "last_error": "x", "consecutive_failures": 3, "url": "u"}}, True),
    ],
)
def test_state_payload_problem(kw: dict[str, Any], problem: bool) -> None:
    payload = state_payload(status(**kw))
    assert payload["problem"] is problem
    if payload["pull"]:
        assert "url" not in payload["pull"]


def test_state_payload_truncates_error() -> None:
    payload = state_payload(status(last_error={"at": "t", "message": "x" * 1000}))
    assert len(payload["last_error"]["message"]) == 255


def test_discovery_payload() -> None:
    payload = discovery_payload(MqttConfig(enabled=True, host="broker"), version="9.9.9")
    assert payload["origin"]["sw_version"] == "9.9.9"
    assert payload["device"]["identifiers"] == ["trmnl_it8951_bridge"]
    components = payload["components"]
    ids = [c["unique_id"] for c in components.values()]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("trmnl_it8951_bridge_") for i in ids)
    assert all(c["availability_topic"] == f"{BASE}/availability" for c in components.values())
    assert components["refresh"]["command_topic"] == f"{BASE}/cmd/refresh"
    assert components["image"]["image_topic"] == f"{BASE}/image"
    assert "starting" in components["status"]["options"]


def test_custom_base_topic() -> None:
    cfg = MqttConfig(enabled=True, host="b", base_topic="epd/", device_id="kitchen")
    assert cfg.base == "epd"
    assert Mqtt(cfg, dict, print, lambda: None).discovery_topic == "homeassistant/device/kitchen/config"


@pytest.mark.parametrize("kw", [{"enabled": True}, {"device_id": "has space"}])
def test_invalid_config(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - pydantic's ValidationError is a ValueError
        MqttConfig(**kw)


# -- client behaviour --------------------------------------------------------- #


@dataclass
class FakeClient:
    published: list[tuple[str, Any, bool]] = field(default_factory=list)
    subscribed: list[str] = field(default_factory=list)
    inbox: asyncio.Queue[SimpleNamespace | None] = field(default_factory=asyncio.Queue)
    fail_connect: bool = False

    async def __aenter__(self) -> FakeClient:
        if self.fail_connect:
            raise aiomqtt.MqttError("refused")
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def publish(self, topic: str, payload: Any = None, qos: int = 0, retain: bool = False) -> None:
        self.published.append((topic, payload, retain))

    async def subscribe(self, topic: str) -> None:
        self.subscribed.append(topic)

    @property
    def messages(self) -> AsyncIterator[SimpleNamespace]:
        async def gen() -> AsyncIterator[SimpleNamespace]:
            while (m := await self.inbox.get()) is not None:
                yield m

        return gen()

    def send(self, topic: str, payload: bytes = b"PRESS", retain: bool = False) -> None:
        self.inbox.put_nowait(SimpleNamespace(topic=topic, payload=payload, retain=retain))

    def topics(self, topic: str) -> list[Any]:
        return [p for t, p, _ in self.published if t == topic]


async def until(cond: Callable[[], bool], limit_s: float = 5.0) -> None:
    deadline = time.monotonic() + limit_s
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


@dataclass
class Harness:
    client: FakeClient = field(default_factory=FakeClient)
    status: dict[str, Any] = field(default_factory=status)
    current: Frame | None = None
    commands: list[Command] = field(default_factory=list)

    def mqtt(self) -> Mqtt:
        cfg = MqttConfig(enabled=True, host="broker", publish_interval_s=0.01)
        return Mqtt(
            cfg,
            lambda: self.status,
            self.commands.append,
            lambda: self.current,
            client_factory=lambda: cast(aiomqtt.Client, self.client),
        )


def test_session_publishes_on_change_and_handles_messages() -> None:
    async def go() -> None:
        h = Harness()
        mqtt = h.mqtt()
        c = h.client
        task = asyncio.create_task(mqtt.run())
        await until(lambda: len(c.topics(f"{BASE}/state")) == 1)
        assert mqtt.snapshot() == {"connected": True, "last_error": None}
        assert (f"{BASE}/availability", "online", True) in c.published
        assert set(c.subscribed) == {f"{BASE}/cmd/#", "homeassistant/status"}
        assert json.loads(c.topics("homeassistant/device/trmnl_it8951_bridge/config")[0])["components"]

        # unchanged state is not re-sent; a change is
        await asyncio.sleep(0.05)
        assert len(c.topics(f"{BASE}/state")) == 1
        h.status = status(state="updating")
        await until(lambda: len(c.topics(f"{BASE}/state")) == 2)

        # image only when the frame hash changes
        h.current = frame("a")
        await until(lambda: len(c.topics(f"{BASE}/image")) == 1)
        assert c.topics(f"{BASE}/image")[0].startswith(b"\x89PNG")
        await asyncio.sleep(0.05)
        assert len(c.topics(f"{BASE}/image")) == 1

        # commands; retained and unknown ones are ignored
        c.send(f"{BASE}/cmd/clear", retain=True)
        c.send(f"{BASE}/cmd/bogus")
        c.send(f"{BASE}/cmd/refresh")
        c.send(f"{BASE}/cmd/clear")
        await until(lambda: len(h.commands) == 2)
        assert h.commands == [Command.REFRESH_FULL, Command.CLEAR]

        # HA birth message re-publishes discovery
        c.send("homeassistant/status", b"online")
        await until(lambda: len(c.topics("homeassistant/device/trmnl_it8951_bridge/config")) == 2)

        # stopping publishes offline
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c.published[-1] == (f"{BASE}/availability", "offline", True)
        assert mqtt.connected is False

    asyncio.run(go())


def test_reconnects_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trmnl_it8951_bridge.mqtt.BACKOFF_MIN_S", 0.01)

    async def go() -> None:
        h = Harness()
        h.client.fail_connect = True
        mqtt = h.mqtt()
        task = asyncio.create_task(mqtt.run())
        await until(lambda: mqtt.last_error is not None)
        assert mqtt.snapshot() == {"connected": False, "last_error": "MqttError: refused"}

        h.client.fail_connect = False
        await until(lambda: mqtt.connected)
        assert mqtt.last_error is None

        # stream ends (connection lost): state is re-published after reconnecting
        h.client.inbox.put_nowait(None)
        await until(lambda: len(h.client.topics(f"{BASE}/state")) >= 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())


def test_runtime_wiring(make_settings: SettingsFactory) -> None:
    from trmnl_it8951_bridge.driver.fake import FakePanel
    from trmnl_it8951_bridge.runtime import Runtime

    off = Runtime(make_settings(), FakePanel(240, 160))
    assert off.mqtt is None
    assert off.status_json()["mqtt"] is None

    on = Runtime(
        make_settings(mqtt={"enabled": True, "host": "broker", "password": "pw"}), FakePanel(240, 160)
    )
    assert on.mqtt is not None
    js = on.status_json()
    assert js["mqtt"] == {"connected": False, "last_error": None}
    assert "pw" not in json.dumps(js)
