# Project context for AI assistants

## What this repository contains

`pylizlib` is a Python utility library for application configuration, data and text handling, filesystem and archive operations, media processing, and optional AI and Qt features. It requires Python 3.12 or later and uses `uv` with `pyproject.toml` and `uv.lock` to manage dependencies.

The project is both an importable library and a source for optional application and UI components. Optional dependency groups are defined in `pyproject.toml`; do not assume AI, media, or Qt dependencies are installed in the base environment.

## Package map

| Path | Responsibility |
| --- | --- |
| `pylizlib/core/app/` | Application configuration and INI/TOML helpers |
| `pylizlib/core/data/` | General data helpers and text search, encoding, matching, and previews |
| `pylizlib/core/domain/`, `handler/`, `log/`, `network/` | Shared domain models, operation handlers, logging, and network helpers |
| `pylizlib/core/os/paths/` | Lexical path spelling and normalization, locations, identity, containment, and safety checks |
| `pylizlib/core/os/filesystem/` | Directory and file operations, file-type checks, capacity, tree scans, metadata, atomic writes, and durability primitives |
| `pylizlib/core/os/archives/zip/` | ZIP validation, extraction, and publication primitives |
| `pylizlib/core/os/windows/` | Windows drives, process/service inspection, commands, security descriptors, and alternate data streams |
| `pylizlib/core/network/` | HTTP requests, response wrappers, SSL helpers, and downloads |
| `pylizlib/core/os/path.py`, `file.py`, `utils.py` | Compatibility facades; new code should import from the focused modules above |
| `pylizlib/media/` | Media models and processing utilities |
| `pylizlib/ai/` | Optional AI media scanning providers and orchestration |
| `pylizlib/qt/`, `pylizlib/qtfw/` | Optional Qt and Qt widget support |
| `test/unit/` | Unit tests mirroring the relative package and module paths under `pylizlib/` |
| `test/integration/<feature>/` | Public workflows grouped by feature, such as Qt operations, or AI media scanning |
| `test/support/` | Shared test helpers and fixtures used across unit and integration suites |

## Testing and quality

Unit tests live under `test/unit/` and mirror source paths: for example, `pylizlib/core/network/req.py` is tested from `test/unit/core/network/req.py`. Multi-module public workflows belong under `test/integration/<feature>/`; Qt, qtfw, and AI workflows are grouped by feature there.

Common project checks are `make lint`, `make format-check`, and `make test`. The full test target enables the `media` extra; optional AI integration tests may require additional extras, model files, or network access. CI also runs filesystem contracts across Linux, macOS, and Windows, so avoid relying on one platform's filesystem behavior.

## Compatibility and change guidance

- Prefer focused changes over broad refactors. Preserve public re-exports and compatibility facades unless a task explicitly changes them.
- Keep new filesystem/path helpers in `core/os/paths/` or `core/os/filesystem/`; keep HTTP transfer code in `core/network/`. The root `core/os/path.py`, `file.py`, and `utils.py` modules preserve legacy imports and should not accumulate new implementation.
- For filesystem changes, test both success and relevant failure paths. Verify that a failed preflight leaves targets untouched and that cleanup after a committed operation cannot trigger rollback.
- Keep tests deterministic and offline by default. Use synthetic files instead of downloaded media for filesystem scenarios.
- Update the subsystem guide when behavior or operational guarantees change.
