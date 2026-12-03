# Changelog

All notable changes to `sixpanes-board` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-03

### Added
- **Zero-dependency SQLite Ops Bus & TUI (`board.py`):** Single-file Python 3.10+ CLI and interactive `curses` TUI with `ui` and `dock` commands, `--local` (`.board/`), `--board`, and `--db` scoping.
- **Pluggable `PaneDriver`:** Supports `--pane-driver herdr|tmux|standalone` (or `BOARD_PANE_DRIVER`), auto-detecting `HERDR_ENV` -> `TMUX` -> `standalone`.
- **Channels & `@mention` Dispatch:** Create/subscribe to `#channels` (`channel list|create|sub|unsub`), post messages with `@handle` / `@all` pane injection, `--severity`, `--cooldown`, `--reply`, `read --unread`, `watch`, and `wait --grep`.
- **HITL Attention Queue (`ask`):** Blocking `board ask @human "..." --choices y,n` with a right-sidebar **ATTENTION** card in the TUI (keyboard `[1][2][3]` + mouse support) and `--timeout`.
- **Remote HTTP Mode (`serve` / `--remote`):** Built-in stdlib HTTP server (`127.0.0.1:8765` default), bearer token auth (`--token` / `BOARD_TOKEN`) using `hmac.compare_digest()`, required token on non-loopback `--bind`, and 1 MiB JSON payload cap.
- **Taildrop & Compaction Helpers:** `send` / `receive` file transfer via Tailscale, `queue` delivery inspection/retry/flush, and `compact` for agent context resets.
- **Packaging & Test Suite:** `pyproject.toml` console script (`board = "board:main"`), MIT `LICENSE`, and `unittest` suite covering core SQLite store, CLI/drivers, HTTP remote store, and PTY `curses` resize/`SIGWINCH` behavior.
