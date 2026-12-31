# 0017. Publish images for pull requests from this repository

- Status: Accepted (changes the PR part of [0014](0014-image-tags.md))
- Date: 2026-12-31

## Context

Testing a change on the Pi before merging meant building the image on the Pi from a checkout. Merging first isn't an option, because a `feat:`/`fix:` merge cuts a release ([0016](0016-semantic-release.md)). The repository is public, so anyone can open a pull request from a fork.

## Options

1. Keep building PR images without publishing them; build on the Pi to test.
2. Publish `pr-N` for pull requests whose branch is in this repository; fork PRs still only build.
3. Publish an image for every branch push.

## Decision

Option 2. The image job pushes `ghcr.io/stefans22/trmnl-it8951-bridge:pr-N` when the PR's head repository is this repository. Branches can only be pushed by people with write access, so the code is trusted. Fork PRs build without logging in to the registry; GitHub gives them a read-only token anyway. `pull_request_target` is not used, because it would run fork code with write access.

## Consequences

- To test a branch: open a PR, wait for CI, pull `pr-N` on the Pi.
- `pr-N` tags stay in GHCR after the PR is closed (public packages cost nothing). Delete old ones by hand in the package settings if they pile up.
- `pr-N` images are unreviewed work in progress. `latest` and the version tags stay the ones to run.
