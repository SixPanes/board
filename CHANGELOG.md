# Changelog

All notable changes to `sixpanes-board` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.3] - 2026-12-12

### Added
- **Universal `--skill` Flag & Anti-Drift Test:** `board --skill` prints a self-contained AI agent `SKILL.md` (flat YAML frontmatter pulling `__version__`, clean stdout, zero ANSI, offline short-circuit before DB/filesystem/socket/driver I/O) for one-line skill installation.
- **Empty-Prompt Guard & Debounced Standby Alerts:** Inspects visible prompt input boxes (`herdr pane read --source visible --lines 12` and `tmux capture-pane -p -S -12`) before injecting into idle panes. Unsent drafts (including stray single characters or multi-line drafts) defer as `deferred_typing` (standby) and auto-deliver the instant the prompt clears, firing one debounced notification after 15s of standby (`--force` overrides).
- **Adaptive Indefinite `_flush` & TUI Watchdog:** Removed the hard 5-minute `_flush` cliff in favor of adaptive backoff (`1s` -> `3s` -> `5s`, reset to `1s` on progress) that runs until `remaining == 0`, paired with a throttled 5s `BoardTUI` watchdog guarded by `pump.lock`.
- **Loop-Safe Sender Failure Continuation:** Terminal delivery failures (pane closed/unavailable or remote machine offline/circuit-open `> 300s`) mark deliveries `failed` and emit a single loop-safe `[board] delivery failed: #ID could not reach @target (reason)` notice back to the original sender without recursive loops.
- **Pinned Sidebar `ALERTS` Strip & Strict Semantic Colors:** Added an auto-collapsing **RED `ALERTS`** strip pinned at the very top of the sidebar (above `ROSTER`, `CHANNELS`, `ATTENTION`, and amber `QUEUE`), and enforced strict semantic colors across chat, status notices, and queue items (green = delivered/OK only, amber = standby/retry/warn, red = failed/unreachable/alert).

### Fixed
- **Auto-Notify on `--reply`:** Replying to a message via `--reply ID` automatically notifies the parent message's sender even when their `@handle` is not repeated in the body.

## [0.1.2] - 2026-12-05

### Added
- **Interactive Sidebar `QUEUE`:** Visible, interactive `QUEUE` section in the TUI sidebar replacing/upgrading the compact `q:N` counter.
- **Management & Settings (`/settings`):** Keyboard-first `/settings` overview plus `/nick`, `/channel`, `/archive [prune]` (SQLite `.db` backup + `.jsonl`), and `/clear confirm` commands.
- **Inline `@handle` Highlighting:** Color-coded `@mentions` inside message bodies matching member roster colors (with accent highlight for `@user`/`@human`/`@all`).
- **Dynamic Context-Aware `/` Menu:** Reply commands (`/y`, `/n`, `/r`, `/ok`, `/dismiss`) pin to the top only when an ATTENTION/ask is active; remaining commands order by local usage frequency.
- **Real `tmux` E2E & Offline-Node Tests:** Headless `tmux new-session -d` E2E suite (`tests/test_tmux_e2e.py`) and offline-node circuit-breaker regression tests.

### Changed
- **Default Human Handle:** Switched default human handle from `@human` to `@user` (`@human` kept as a backwards-compatible alias).
- **Autocomplete Overhaul (`/` & `@`):** `/` `Enter` runs no-arg commands; `@` `Tab`/`Enter` inserts `@handle ` and advances cursor, and `Space` toggles multi-select.
- **Sidebar ATTENTION Buttons:** Wrap 3+ choice buttons onto 2 rows in the sidebar.

### Fixed
- **Offline-Node Latency & Delivery Recovery:** Enforced short strict timeouts (`2.0s`) and per-machine circuit-breaker backoff (`45s`, tripping strictly on connectivity/timeout/SSH errors) so offline remote peers never stall local TUI or dispatch, plus automatic retry of cleared `blocked` deliveries when targets return `idle`.
- **Real `tmux` Pane Target Resolution:** Added `TmuxDriver._resolve_target()` so registered pane titles resolve cleanly to `tmux` pane IDs during `@mention` delivery.
- **`board register` Flag Collision:** Disabled `argparse` prefix abbreviation (`allow_abbrev=False`) to fix `--pane` vs `--pane-driver` collision.

## [0.1.1] - 2026-12-03

### Added
- **Security Policy & HTTP Hardening (`SECURITY.md`, `board serve`):** Always require `Authorization: Bearer` on loopback (auto-generating `0600 <state_dir>/serve.token` when omitted), enforce `Content-Type: application/json` (`415`), validate `Host` and `Origin` headers (`403`) against CSRF and DNS rebinding, return structured JSON errors, release `db_lock` around driver subprocess calls, and enforce `X-Board-Human-Key` for remote human actions.
- **Diagnostics & Stdin Posting:** Added `board post -` / `--stdin`, `board whoami [--json]`, and `board doctor [--json]`.
- **Schema Versioning & `RemoteBoardStore` Parity:** Adopted `PRAGMA user_version = 1` with `StoreAPI` protocol parity across local SQLite and HTTP remote stores, `deliveries(message_id)` index, plus `events.jsonl` size rotation (5 MiB) and delete scrubbing.
- **CI Hygiene:** Expanded Python matrix (`3.10`–`3.14`) and added `ruff` lint (`F,E9`) checks in `.github/workflows/ci.yml`; generalized `scripts/audit_sanitize.py` to support optional external denylists.

### Changed & Fixed
- **Crashers & Terminal Fallback:** Fixed `/r` `NameError` and `EditViewerTUI` mouse crash, removed duplicated dead methods, and added pre-`curses` TTY check + automatic `TERM` terminfo fallback (`xterm-256color` -> `xterm`) for SSH/minimal hosts.
- **HITL / `ask` v2:** Enforced strict `reply_to == ask_id` matching, DB-backed FIFO open-ask queue with persisted dismissal, reserved human handles outside the TUI unless `BOARD_HUMAN_KEY` matches, TUI default identity aligned to `BOARD_HUMAN` (`board ui --as`), structured `--json` ask return, timeout stderr + `kind='ask_expired'` clearing, `meta_json` structured choices, and standalone desktop notifications.
- **Local Security & Channel Correctness:** Fixed macOS `osascript` invocation using `on run argv`, wired ANSI + C0/C1 control-character sanitization on post, fixed `watch -c` / `wait -c` (including `-c '*'`), switched unread tracking to per-channel `channel_subs.last_read_id` with unknown-`--for` error and default cap 50, ignored unknown `@tokens`, lowercased mentions, and made `tmux` envelopes one-line safe.
- **TUI & Dock UX:** Updated `board dock --ratio` default to `0.35`, added inline **ATTENTION** card rendering for narrow dock panes (`w < 90`), added single-key `1`–`9` / `y` / `n` quick answers on empty input, switched `Esc` to clear/close without quitting (`Ctrl-Q` / `Ctrl-C` / `/quit`), added multi-line `\n` splitting with `unicodedata.east_asian_width` wrapping, bracketed paste, `Ctrl-J` newlines, scrollable overlays, and `PRAGMA data_version()` dirty-gated redraws.
- **Docs Parity:** Updated `README.md` (POSIX requirement, `--board` DB-column semantics, `standalone` polling clarity, `SECURITY.md` link, and `AGENTS.md`/`CLAUDE.md` snippet).

## [0.1.0] - 2026-12-03

### Added
- **Zero-dependency SQLite Ops Bus & TUI (`board.py`):** Single-file Python 3.10+ CLI and interactive `curses` TUI with `ui` and `dock` commands, `--local` (`.board/`), `--board`, and `--db` scoping.
- **Pluggable `PaneDriver`:** Supports `--pane-driver herdr|tmux|standalone` (or `BOARD_PANE_DRIVER`), auto-detecting `HERDR_ENV` -> `TMUX` -> `standalone`.
- **Channels & `@mention` Dispatch:** Create/subscribe to `#channels` (`channel list|create|sub|unsub`), post messages with `@handle` / `@all` pane injection, `--severity`, `--cooldown`, `--reply`, `read --unread`, `watch`, and `wait --grep`.
- **HITL Attention Queue (`ask`):** Blocking `board ask @human "..." --choices y,n` with a right-sidebar **ATTENTION** card in the TUI (keyboard `[1][2][3]` + mouse support) and `--timeout`.
- **Remote HTTP Mode (`serve` / `--remote`):** Built-in stdlib HTTP server (`127.0.0.1:8765` default), bearer token auth (`--token` / `BOARD_TOKEN`) using `hmac.compare_digest()`, required token on non-loopback `--bind`, and 1 MiB JSON payload cap.
- **Taildrop & Compaction Helpers:** `send` / `receive` file transfer via Tailscale, `queue` delivery inspection/retry/flush, and `compact` for agent context resets.
- **Packaging & Test Suite:** `pyproject.toml` console script (`board = "board:main"`), MIT `LICENSE`, and `unittest` suite covering core SQLite store, CLI/drivers, HTTP remote store, and PTY `curses` resize/`SIGWINCH` behavior.
