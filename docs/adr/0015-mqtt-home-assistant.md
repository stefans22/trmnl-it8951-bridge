# 0015. MQTT client with Home Assistant discovery for status and commands

- Status: Accepted
- Date: 2026-11-15

## Context

The bridge's state (worker state, last update, errors, current image) is only visible through `/api/status` and the status page. Commands (full refresh, clear) are only reachable over HTTP. Users run Home Assistant anyway (the TRMNL add-on lives there) and want the bridge to show up as a device with entities they can put on a dashboard, alert on, and automate.

Constraints from earlier decisions:

- Only the display worker touches the panel. Every command goes through the mailbox ([0006](0006-concurrent-push-pull-single-worker.md)).
- `/health` must not depend on external systems ([0009](0009-health-excludes-addon.md)). A broker outage is the same case as an add-on outage.
- Config is one pydantic model, YAML + `EPD_*` env, secrets as `SecretStr` ([0007](0007-config-yaml-and-env.md)).

## Options

1. **HA `rest` sensors + `rest_command`** against the existing `/api/status`, `/api/refresh`, `/api/clear`. Zero code in the bridge, but every user writes HA YAML by hand, HA polls, there's no availability tracking and no device grouping.
2. **MQTT with HA MQTT discovery.** The bridge announces itself; HA creates a device with entities automatically. State is pushed, availability comes from the broker's last will. Needs a broker (most HA setups already have Mosquitto) and one new dependency.
3. **A custom HA integration** (Python package in HA talking to the HTTP API). Best UX, but a second project to maintain, release and keep compatible with HA versions.

For option 2, the client library:

- **aiomqtt** (asyncio wrapper around paho-mqtt): runs as a task in the existing event loop, like the puller. Small API.
- **paho-mqtt** directly: own network thread and callbacks, would need marshalling into the event loop.

## Decision

Option 2 with **aiomqtt**, off by default (`mqtt.enabled: false`).

### Topics

`<base>` = `mqtt.base_topic`, default `trmnl-it8951-bridge/<mqtt.device_id>`.

| Topic | Direction | Retained | Payload |
|---|---|---|---|
| `<base>/availability` | out | yes | `online` / `offline` (offline is the last will) |
| `<base>/state` | out | yes | JSON, a subset of `/api/status` (below) |
| `<base>/image` | out | yes | PNG of the frame on the panel (`to_png(worker.current.preview)`, same as `/api/image/current.png`), published when `worker.current.hash` changes |
| `<base>/cmd/refresh` | in | no | any payload → `Command.REFRESH_FULL` (HA buttons send `PRESS`) |
| `<base>/cmd/clear` | in | no | any payload → `Command.CLEAR` |
| `<discovery_prefix>/device/<device_id>/config` | out | yes | one device-based discovery payload: `device`, `origin` (name, `sw_version`) and `components` with all entities |
| `<discovery_prefix>/status` | in | – | HA birth message; on `online` the discovery payload is re-published |

`state` JSON: `state`, `problem` (bool, see Problem below), `current` (`source`, `hash`, `displayed_at`) or `null`, `since_full`, `counters`, `last_update`, `last_error` (`{at, message}` or `null`), `pull` (`last_success`, `last_error` as a string, `consecutive_failures`) or `null`. `uptime_s`, `config`, `display` and `pull.next_run` are left out so the payload only changes when something real happens.

### Entities (all from the one `state` topic via `value_template`)

Each entity's `unique_id` is `<device_id>_<key>` (e.g. `trmnl_it8951_bridge_status`), so renaming in HA survives restarts.

| Entity | Type | Notes |
|---|---|---|
| Status | `sensor` (enum) | `starting`, `idle`, `updating`, `recovering`, `error`, `stopped` (`WorkerState` in `state.py`) |
| Problem | `binary_sensor` (`problem`) | `problem` from the state JSON: `state == "error"` or `pull.consecutive_failures >= 3` (one failed pull is a hiccup, not worth a notification) |
| Last update | `sensor` (`timestamp`) | `current.displayed_at` |
| Source | `sensor` | `push` / `pull` |
| Partial updates since full refresh | `sensor` | diagnostic |
| Last error | `sensor` | diagnostic, `last_error.message` (HA state is capped at 255 chars, so truncate) |
| Current image | `image` | `image_topic` = `<base>/image`, `content_type: image/png`; not published while nothing is shown |
| Full refresh | `button` | `<base>/cmd/refresh` |
| Clear | `button` | `<base>/cmd/clear` |

All entities share `availability_topic` = `<base>/availability`.

### Behavior

- A `Mqtt` class in `mqtt.py`, started by `Runtime.start()` as an asyncio task next to the puller, cancelled in `Runtime.stop()` (which publishes `offline` first).
- State publishing: every `mqtt.publish_interval_s` (default 2 s) the task builds the state JSON from `runtime.status_json()` and publishes only if it differs from the last one sent. No change to the worker or `Status`, at the cost of up to 2 s latency.
- Commands call `runtime.command(...)`, the same path as the HTTP API. Messages with the retain flag set are ignored, so a stray retained `cmd/clear` can't clear the panel on every reconnect.
- `Runtime.stop()` publishes a retained `offline` before disconnecting: a clean disconnect does not fire the last will.
- Connection loss: reconnect with exponential backoff (1 s → 60 s), logged, shown in `/api/status` under `mqtt` (`null` when disabled, like `pull`). On reconnect discovery, `online`, state and image are re-published. Never affects `/health`.

### Config (`mqtt` section)

`enabled` (false), `host`, `port` (1883), `username`, `password` (`SecretStr`), `tls` (false), `device_id` (`trmnl_it8951_bridge`), `base_topic` (derived), `discovery_prefix` (`homeassistant`), `publish_interval_s` (2). `host` is required when enabled (same validator pattern as `pull.url`). Env vars follow the existing nested form, e.g. `EPD_MQTT__HOST`, `EPD_MQTT__PASSWORD`. `tls: true` uses the system CA store; client certificates and a custom CA are left out until someone needs them.

## Consequences

- HA users get a device with no YAML, and can automate (e.g. notify on Problem, press Full refresh at night).
- **Security:** MQTT commands bypass `push.token`. Anyone who can publish to `<base>/cmd/#` can refresh or clear the panel, even when `push.token` protects `/api/refresh` and `/api/clear`. The broker's credentials and ACLs are the trust boundary for this path; the docs say so. The commands can't change images or config, so the worst case is a blank or flickering panel until the next frame.
- New runtime dependency `aiomqtt` (pulls in `paho-mqtt`).
- The `image` entity sends the full PNG over the broker on each new frame (tens of KB for a 4-bit grayscale dashboard). Fine for a frame every few minutes.
- Device-based discovery needs a Home Assistant release from late 2024 or newer; the exact minimum version goes into the README after the manual check.
- Not included: setting config from HA (rotation, refresh cadence), pushing images over MQTT, a "pull now" button. They can be added later as extra command topics.

## Implementation plan

1. **Dependency:** add `aiomqtt>=2.3` to `pyproject.toml` dependencies, `uv lock`.
2. **Config** (`config.py`): `MqttConfig` section + `Settings.mqtt`; validator for `host`. Document every field in `docs/configuration.md` (enforced by `tests/test_config.py`), add example to `config.example.yaml` and `compose.example.yaml`.
3. **`mqtt.py`:**
   - pure functions `state_payload(status_json) -> dict` and `discovery_payload(cfg, version) -> dict`;
   - `Mqtt.run()`: connect with last will, publish discovery + `online`, subscribe to `<base>/cmd/#` and `<discovery_prefix>/status`, then run the publish loop and the message loop concurrently; reconnect loop with backoff around it.
4. **Runtime** (`runtime.py`): create `Mqtt` when enabled, start/stop it like the puller, add `"mqtt": {"connected": …, "last_error": …}` to `status_json()`.
5. **Tests:**
   - `state_payload` / `discovery_payload`: unit tests (topics, unique ids, availability on every entity, `origin` present, no `uptime_s`).
   - command dispatch, ignoring retained commands, "publish only on change" and image publish on hash change, with a fake client object injected into `Mqtt` (no broker in CI).
   - keep coverage ≥ 90 %.
6. **Docs:** new section 3.12 MQTT in `docs/design.md` (with a mermaid sequence: connect → discovery → state/command), HA setup section in `README.md` (broker, credentials, ACL note), add this ADR to `docs/adr/README.md` and set it to Accepted once merged.
7. **Manual check** against a real Mosquitto + HA: device appears, entities update after a push, buttons trigger refresh/clear, entities go unavailable when the container stops and when it is killed (last will), device comes back after an HA restart (birth message). Note the HA version used.
