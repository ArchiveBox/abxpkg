---
name: abxpkg
description: Use this when working on binary/package provider resolution, installs, updates, CLI execution, env activation, provider cache, and provider tests.
---

# abxpkg

## Purpose

`abxpkg` is the binary/package provider library and CLI for resolving, installing, updating, running, and inspecting runtime dependencies.

## Shared Rules

Before starting, read and follow the full `AGENTS.md` in this repo’s root.

For callers, see [abx-plugins](https://github.com/ArchiveBox/abx-plugins/blob/main/skills/abx-plugins/SKILL.md) for binary declarations and [abx-dl](https://github.com/ArchiveBox/abx-dl/blob/main/skills/abx-dl/SKILL.md) for installation through the CLI.

## Development Setup

```bash
uv sync
uv run abxpkg --help
uv run abxpkg version
```

## User-Facing Setup

```bash
uv tool install abxpkg
abxpkg version
```

## Basic Usage

<!-- pytest.mark.live_required -->
```bash
uv run abxpkg load wget
uv run abxpkg install yt-dlp
uv run abxpkg run wget --version
uv run abxpkg env yt-dlp
uv run abxpkg search chromium
uv run abx yt-dlp --help
```

## Verification

Run `uv run pytest tests/test_chromewebstoreprovider.py -q` for targeted provider
verification.

Provider-specific logic belongs in provider classes. Shared provider infrastructure should stay provider-agnostic.
