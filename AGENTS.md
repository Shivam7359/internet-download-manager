# AGENTS.md — Prism v2 Refactor (Option A)

## Architecture & Scope
- Strictly follow `ARCH_CONTRACT.md` at the repo root.
- Keep every newly created or refactored file <= 350-400 lines.
- Hard boundary: `engine/` must NEVER import `core`, `ui`, `PyQt6`, or `sqlite3`.
- Never delete legacy files (`core/assembler.py`, root `extension/*.js`, `desktop/`, etc.) until their replacement passes tests and all references are migrated.

## Cross-Platform & Windows Safety (Mandatory)
- Production target includes Windows 11 even though CI/Codex runs on Linux.
- NEVER use POSIX-only `os.pwrite()` or `fcntl`. Use synchronized `seek()` + `write()` offloaded via `asyncio.to_thread()`.
- Always close all `.part` file handles before `os.replace()` and wrap final rename in bounded `PermissionError` retries.
- For UI tests in headless Linux, run with `QT_QPA_PLATFORM=offscreen`.

## Verification Commands
- Before committing any task, run: `pytest -q`
- All new tests must be fast (<15 seconds total), deterministic, and require zero external internet access (bind local test servers to `127.0.0.1:0`).

## Git & PR Rules
- Work on ONE phase per task.
- Keep diffs clean and minimal; do not modify unrelated legacy files.
- Include exact `pytest` pass/fail output in the final summary.
