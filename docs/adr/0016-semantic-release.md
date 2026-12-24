# 0016. Versions and releases with python-semantic-release

- Status: Accepted (extends [0014](0014-image-tags.md))
- Date: 2026-12-24

## Context

Until now there were no versions: `pyproject.toml` said `0.1.0` and the only image tag was `latest`. ADR 0014 shaped CI for semantic-release and listed what it needs (tag pipelines, Conventional Commits, version bump in `pyproject.toml`). The existing history is already pushed and doesn't use Conventional Commits; it won't be rewritten.

## Options

1. **semantic-release (Node)** with plugins for the Python version bump. Needs Node and a plugin chain in a Python project.
2. **python-semantic-release (PSR)**: same model, bumps `pyproject.toml` natively, configured in `[tool.semantic_release]`.
3. Manual tags. No tooling, but versions depend on someone remembering.

## Decision

Option 2, PSR 10.x, run with `uvx` in CI (pinned version).

- **Start:** the version is set to `1.0.0` by hand and tagged `v1.0.0` on that commit. PSR only looks at commits after the newest version tag, so the older non-conventional commits don't matter.
- **Commits:** [Conventional Commits](https://www.conventionalcommits.org/) from now on. `feat` → minor, `fix`/`perf` → patch, `!` or `BREAKING CHANGE:` → major; `docs`, `ci`, `chore`, `test`, `refactor`, `build`, `style` → no release.
- **CI:** a `release` job runs on pushes to `main` after lint and tests. It runs `semantic-release version`, which bumps `pyproject.toml`, runs `uv lock` (so `uv.lock` carries the same version), updates `CHANGELOG.md`, commits `chore(release): X.Y.Z`, tags `vX.Y.Z`, pushes and creates a GitHub release.
- **Image:** tags pushed with `GITHUB_TOKEN` don't start workflows, so the image job of the same run builds the release: it checks out the version tag on HEAD (if any) and adds `X.Y.Z`, `X.Y` and `X` to `latest`. A hand-pushed tag on the commit main points to (as for `v1.0.0`) is picked up the same way.
- **No maintenance branches** yet. Releases only come from `main`.

## Consequences

- Every image built from a release reports its version in `/api/status`.
- The release job pushes a commit to `main` with `GITHUB_TOKEN`. If `main` gets branch protection that blocks this, the job needs a GitHub App token or a bypass rule.
- The release commit doesn't trigger CI again (`GITHUB_TOKEN` pushes never do), so it isn't tested on its own; it only changes version strings and the changelog.
- Squash merges: the PR title becomes the commit message, so it has to be a Conventional Commit.
- Maintenance branches would need the push trigger and PSR branch config extended, and must not move `latest` (as noted in 0014).
