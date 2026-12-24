# AGENTS.md

Guidance for coding agents working in this repository. Humans: see [README.md](README.md).

## What this is

A Python 3.12 service (FastAPI + a display worker thread) that receives or fetches dashboard images from the TRMNL Home Assistant add-on and draws them on a Waveshare IT8951 e-paper panel over SPI/GPIO, with partial updates. It ships as a `linux/arm64` container for a Raspberry Pi 3.

Read before larger changes: [docs/requirements.md](docs/requirements.md), [docs/design.md](docs/design.md), [docs/adr/](docs/adr/README.md).

## Commands

```sh
uv sync                                                             # .venv with dev tools
uv run pytest --cov                                                 # tests, coverage must stay >= 90 %
uv run ruff check . && uv run ruff format --check . && uv run mypy  # lint, same as CI
```

Run locally against the simulated panel (no hardware needed):

```sh
EPD_PANEL__VCOM=-1.5 EPD_PANEL__DRIVER=fake EPD_STORAGE__DATA_DIR=.data uv run trmnl-it8951-bridge
```

## Layout

- `src/trmnl_it8951_bridge/`: `config.py` (pydantic settings), `app.py` (HTTP API), `runtime.py` (wiring), `worker.py` (the only code that touches the panel), `mailbox.py`, `pipeline.py`, `diff.py`, `policy.py`, `pull.py`, `state.py`.
- `src/trmnl_it8951_bridge/driver/`: IT8951 protocol (`it8951.py`), SPI/GPIO transport (`transport.py`, Pi only), `fake.py` (simulated panel used by tests).
- `tests/`: pytest, no hardware. `tools/hw_smoketest.py`: manual on-device test.
- `docs/waveshare/` and `docs/development-diary.md` are local-only and git-ignored. Don't add them; refer to the upstream [Waveshare IT8951-ePaper](https://github.com/waveshareteam/IT8951-ePaper) repository instead.

## Rules

- **Only the display worker talks to the panel.** Every input (push, pull, API commands) goes through the mailbox (ADR 0006).
- **`/health` must not depend on external systems** such as the add-on (ADR 0009).
- **Config:** one pydantic model, YAML plus `EPD_*` env vars with `__` for nesting, secrets as `SecretStr` (ADR 0007). Every config field must be documented in `docs/configuration.md`; `tests/test_config.py` enforces it. Update `config.example.yaml` too.
- **Tests:** CI has no hardware. Use `FakePanel`, and inject fakes instead of hitting the network. Warnings are errors.
- **Decisions:** a change in architecture, dependencies, CI or public behavior gets an ADR in `docs/adr/` (copy `template.md`, next number, add it to the index).
- **Docs:** Markdown in `docs/`, diagrams in Mermaid. Keep README, design and requirements in line with the code.
- **Commits:** [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `ci:`, `chore:`, `test:`, `refactor:`, `!` for breaking). They decide the next version: python-semantic-release cuts releases from `main` in CI (ADR 0016). Never edit the version in `pyproject.toml` or `CHANGELOG.md` by hand.
- **Image:** `linux/arm64` only. Keep `Dockerfile` hadolint-clean.
