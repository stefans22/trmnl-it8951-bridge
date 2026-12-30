"""MQTT client: status and commands for Home Assistant via MQTT discovery (ADR 0015, design §3.12)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
from collections.abc import Callable
from typing import Any, get_args

import aiomqtt

from . import __version__
from .config import MqttConfig
from .mailbox import Command
from .pipeline import Frame, to_png
from .state import WorkerState

log = logging.getLogger(__name__)

PULL_FAILURES_FOR_PROBLEM = 3  # one failed pull is a hiccup, three in a row are worth a notification
MAX_STATE_LEN = 255  # HA rejects longer entity states
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 60.0
REPO_URL = "https://github.com/stefans22/trmnl-it8951-bridge"

COMMANDS = {"refresh": Command.REFRESH_FULL, "clear": Command.CLEAR}


def state_payload(status: dict[str, Any]) -> dict[str, Any]:
    """The subset of ``/api/status`` published on ``<base>/state``; only changes when something real does."""
    cur = status.get("current")
    pull = status.get("pull")
    err = status.get("last_error")
    pull_failures = pull["consecutive_failures"] if pull else 0
    return {
        "state": status["state"],
        "problem": status["state"] == "error" or pull_failures >= PULL_FAILURES_FOR_PROBLEM,
        "current": {k: cur[k] for k in ("source", "hash", "displayed_at")} if cur else None,
        "since_full": status["since_full"],
        "counters": status["counters"],
        "last_update": status["last_update"],
        "last_error": {"at": err["at"], "message": err["message"][:MAX_STATE_LEN]} if err else None,
        "pull": (
            {k: pull[k] for k in ("last_success", "last_error", "consecutive_failures")} if pull else None
        ),
    }


def discovery_payload(cfg: MqttConfig, version: str = __version__) -> dict[str, Any]:
    """One device-based discovery message with all entities, all fed by ``<base>/state``."""
    base = cfg.base
    common = {"availability_topic": f"{base}/availability"}
    state = {**common, "state_topic": f"{base}/state"}
    diagnostic = {"entity_category": "diagnostic"}
    entities: dict[str, dict[str, Any]] = {
        "status": {
            "platform": "sensor",
            "name": "Status",
            "device_class": "enum",
            "options": list(get_args(WorkerState)),
            "value_template": "{{ value_json.state }}",
            **state,
        },
        "problem": {
            "platform": "binary_sensor",
            "name": "Problem",
            "device_class": "problem",
            "value_template": "{{ 'ON' if value_json.problem else 'OFF' }}",
            **state,
        },
        "last_update": {
            "platform": "sensor",
            "name": "Last update",
            "device_class": "timestamp",
            "value_template": "{{ value_json.current.displayed_at if value_json.current else None }}",
            **state,
        },
        "source": {
            "platform": "sensor",
            "name": "Source",
            "value_template": "{{ value_json.current.source if value_json.current else None }}",
            **state,
        },
        "since_full": {
            "platform": "sensor",
            "name": "Partial updates since full refresh",
            "value_template": "{{ value_json.since_full }}",
            **diagnostic,
            **state,
        },
        "last_error": {
            "platform": "sensor",
            "name": "Last error",
            "value_template": "{{ value_json.last_error.message if value_json.last_error else None }}",
            **diagnostic,
            **state,
        },
        "image": {
            "platform": "image",
            "name": "Current image",
            "image_topic": f"{base}/image",
            "content_type": "image/png",
            **common,
        },
        "refresh": {
            "platform": "button",
            "name": "Full refresh",
            "command_topic": f"{base}/cmd/refresh",
            **common,
        },
        "clear": {"platform": "button", "name": "Clear", "command_topic": f"{base}/cmd/clear", **common},
    }
    for key, entity in entities.items():
        entity["unique_id"] = f"{cfg.device_id}_{key}"
    return {
        "device": {
            "identifiers": [cfg.device_id],
            "name": "TRMNL e-paper display",
            "model": "IT8951 e-paper bridge",
            "sw_version": version,
        },
        "origin": {"name": "trmnl-it8951-bridge", "sw_version": version, "support_url": REPO_URL},
        "components": entities,
    }


class Mqtt:
    """Keeps a broker connection, publishes state and image, turns command messages into mailbox commands."""

    def __init__(
        self,
        cfg: MqttConfig,
        status: Callable[[], dict[str, Any]],
        command: Callable[[Command], None],
        current: Callable[[], Frame | None],
        *,
        client_factory: Callable[[], aiomqtt.Client] | None = None,
    ) -> None:
        self.cfg = cfg
        self._status = status
        self._command = command
        self._current = current
        self._client_factory = client_factory or self._client
        base = cfg.base
        self.availability_topic = f"{base}/availability"
        self.state_topic = f"{base}/state"
        self.image_topic = f"{base}/image"
        self.command_prefix = f"{base}/cmd/"
        self.birth_topic = f"{cfg.discovery_prefix}/status"
        self.discovery_topic = f"{cfg.discovery_prefix}/device/{cfg.device_id}/config"
        self.connected = False
        self.last_error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        return {"connected": self.connected, "last_error": self.last_error}

    def _client(self) -> aiomqtt.Client:
        cfg = self.cfg
        if cfg.host is None:
            raise ValueError("mqtt.host is not set")
        return aiomqtt.Client(
            cfg.host,
            cfg.port,
            username=cfg.username,
            password=cfg.password.get_secret_value() if cfg.password else None,
            identifier=cfg.device_id,
            will=aiomqtt.Will(self.availability_topic, "offline", qos=1, retain=True),
            tls_context=ssl.create_default_context() if cfg.tls else None,
        )

    async def run(self) -> None:
        delay = BACKOFF_MIN_S
        while True:
            try:
                async with self._client_factory() as client:
                    self.connected, self.last_error, delay = True, None, BACKOFF_MIN_S
                    log.info("connected to MQTT broker %s:%s", self.cfg.host, self.cfg.port)
                    try:
                        await self.session(client)
                    except asyncio.CancelledError:
                        # A clean disconnect doesn't fire the last will, so say goodbye ourselves.
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(
                                client.publish(self.availability_topic, "offline", qos=1, retain=True), 2
                            )
                        raise
            except (aiomqtt.MqttError, OSError) as e:
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("MQTT connection lost or failed (%s), retrying in %.0f s", self.last_error, delay)
            except Exception as e:  # never let the client die
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("unexpected error in MQTT client, retrying in %.0f s", delay)
            finally:
                self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)

    async def session(self, client: aiomqtt.Client) -> None:
        """One connection: announce, subscribe, then publish and listen until something fails."""
        await self._announce(client)
        await client.publish(self.availability_topic, "online", qos=1, retain=True)
        await client.subscribe(f"{self.command_prefix}#")
        await client.subscribe(self.birth_topic)
        tasks = [
            asyncio.create_task(self._publish_loop(client), name="mqtt-publish"),
            asyncio.create_task(self._message_loop(client), name="mqtt-messages"),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for t in done:
            t.result()  # re-raise the failure that ended the session

    async def _announce(self, client: aiomqtt.Client) -> None:
        payload = json.dumps(discovery_payload(self.cfg))
        await client.publish(self.discovery_topic, payload, qos=1, retain=True)

    async def _publish_loop(self, client: aiomqtt.Client) -> None:
        last_state: dict[str, Any] | None = None
        last_image: str | None = None  # both reset per session, so a reconnect re-publishes everything
        while True:
            state = state_payload(self._status())
            if state != last_state:
                await client.publish(self.state_topic, json.dumps(state), qos=1, retain=True)
                last_state = state
            frame = self._current()
            if frame is not None and frame.hash != last_image:
                png = await asyncio.to_thread(to_png, frame.preview)
                await client.publish(self.image_topic, png, qos=1, retain=True)
                last_image = frame.hash
            await asyncio.sleep(self.cfg.publish_interval_s)

    async def _message_loop(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            topic = str(message.topic)
            if topic == self.birth_topic:
                if message.payload == b"online":
                    log.info("Home Assistant came online, re-publishing discovery")
                    await self._announce(client)
            elif topic.startswith(self.command_prefix):
                if message.retain:  # a stray retained command would fire on every reconnect
                    log.warning("ignoring retained MQTT command on %s", topic)
                    continue
                cmd = COMMANDS.get(topic.removeprefix(self.command_prefix))
                if cmd is None:
                    log.warning("unknown MQTT command topic %s", topic)
                else:
                    log.info("MQTT command %s", cmd.value)
                    self._command(cmd)
        raise ConnectionError("MQTT message stream ended")
