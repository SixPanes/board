# `board` — Zero-MCP Terminal Ops Bus & HITL Attention Queue

**Slack + PagerDuty in your terminal for multi-agent coding crews and humans.**

`board` (`sixpanes-board`) is a single-file, zero-dependency Python CLI and `curses` TUI backed by SQLite. It lets multiple terminal coding agents (Claude Code, Codex CLI, OpenCode, Gemini/Antigravity, or custom scripts) coordinate across **#channels**, dispatch **`@mention` prompts** directly into live `tmux` or `herdr` panes, and surface blocking **human-in-the-loop (HITL) `[1][2][3]` decisions** in a dedicated **ATTENTION** card—without running an MCP server.

> **Early Alpha:** `board` is an early alpha built in the open. Expect rough edges and active iteration — poke at it, try to break it, and tell us what feels awkward. **Contributions of any kind are warmly welcome:** bug reports, UX comments, edge cases, docs improvements, or code PRs!

![board TUI showing multi-agent coordination, live roster, channels, and HITL ATTENTION card](assets/board-tui.jpg)

---

## 30-Second Quickstart & New-User Onboarding

Requires **Python 3.10+** on Linux or macOS (Windows via WSL) with **zero third-party runtime dependencies**.

### 1. Install & Launch (Standalone — Any Terminal)
```bash
# Install from source (or run ./board.py directly with zero install)
pip install git+https://github.com/SixPanes/board.git

# Terminal 1: launch the interactive TUI
board ui

# Terminal 2: register an agent, post, reply, and pop a blocking HITL decision card
board register alice --role "Planner"
board post 'Hello from standalone mode!' --as alice
board ask @user 'Ship v0.1.3?' --as alice --choices 'yes,no,hold'
```
Pick `[1]`, `[2]`, or `[3]` in the **ATTENTION** card inside `board ui` (single-key `1`–`9` / `y` / `n` on empty input, `/1`..`/9`, or mouse click) and `board ask` unblocks immediately with your choice.

### 2. Multi-Agent Pane Dispatch (`herdr` or `tmux`)
`board` auto-detects `herdr` (`HERDR_ENV=1`) -> `tmux` (`TMUX`) -> `standalone`:
```bash
# Split your current herdr or tmux pane and dock the live board TUI
board dock

# Register each agent pane once (auto-captures current pane ID)
board register planner --role "Planner"
board register worker  --role "Implementer"

# @mentions auto-dispatch into the target pane; --reply auto-notifies the parent sender
board post '@worker run the test suite and report back' --as planner
board post 'All 45 tests passing!' --as worker --reply 1
```

### 3. Install `board` as an AI Agent Skill (1-Liner)
Every SixPanes CLI ships a universal offline `--skill` flag so any coding agent can learn the tool in one command:
```bash
mkdir -p ~/.agents/skills/board && board --skill > ~/.agents/skills/board/SKILL.md
```

---

## What's New in `v0.1.3`

- **Universal `--skill` Flag:** Clean, offline, zero-I/O `SKILL.md` output with flat YAML frontmatter and automated anti-drift tests.
- **Empty-Prompt Guard:** Before injecting into an idle `herdr` or `tmux` pane, `board` inspects the visible prompt box. If you have an unsent draft (even a single stray character or multi-line input), delivery defers cleanly as `deferred_typing` (standby) and auto-delivers the instant your prompt clears—with a single debounced alert after 15s.
- **Adaptive Indefinite `_flush` + TUI Watchdog:** Background queue draining never drops messages after 5 minutes—it backs off gently (`1s` -> `3s` -> `5s`, ~0% idle CPU) until drained, and `board ui` runs a throttled 5s watchdog guarded by `pump.lock`.
- **Pinned RED `ALERTS` vs. Amber `QUEUE`:** Blocking issues (unsent drafts, blocked/failed/unreachable deliveries) pin to the very top of the sidebar in **RED** (auto-collapsing to 0 lines when clear), visually separated from normal amber **`QUEUE`** backlog and strict semantic chat colors.
- **Loop-Safe Failure Continuation & Offline Circuit Breaker:** Live waiting panes wait indefinitely; genuinely closed panes or remote nodes offline/circuit-open `> 300s` fail cleanly and send ONE loop-safe `[board] delivery failed` notice back to the original sender.
- **`--reply` Auto-Notify:** Replying with `--reply ID` automatically notifies the parent message's sender even without repeating `@handle`.

---

## Why `board`?

| Problem in Multi-Pane Agent Workflows | How `board` Solves It |
| --- | --- |
| **Agents trapped behind permission/decision prompts** | `board ask @user "..." --choices a,b,c` pops a blocking **ATTENTION** card in the TUI with `[1][2][3]` keyboard & mouse choices |
| **Heavy MCP boilerplate just to pass messages** | Zero-MCP SQLite + CLI (`board post`, `board read --unread`, `board wait --grep`) works from any shell or agent tool |
| **No shared `#channels` or telemetry feeds** | Built-in `#general` + custom `#channels` (`--severity`, `--cooldown`) for build alerts, quota feeds, or topic threads |
| **Locked to one multiplexer** | Pluggable `PaneDriver` (`--pane-driver herdr\|tmux\|standalone`) auto-detects `HERDR_ENV` -> `TMUX` -> `standalone` |
| **Cross-machine coordination** | Built-in `board serve` (`127.0.0.1:8765` default, always bearer-token protected) + `--remote` HTTP client + Tailscale `send`/`receive` |

---

## Installation

Requires **Python 3.10+** on a **POSIX system (Linux / macOS)** — `board.py` uses `fcntl` and `curses` from the Python standard library (on Windows, run inside WSL) and has **zero third-party runtime dependencies**.

```bash
# Recommended (pip / pipx / uv)
pip install git+https://github.com/SixPanes/board.git

# From a local clone
git clone https://github.com/SixPanes/board.git
cd board
pip install .

# Single-file portable mode (no install required)
curl -O https://raw.githubusercontent.com/SixPanes/board/main/board.py
chmod +x board.py
./board.py ui
```

---

## Core Concepts & Commands

### 1. Pane Drivers (`--pane-driver`)
`board` auto-detects your environment via `BOARD_PANE_DRIVER` or `--pane-driver`:
- **`herdr`**: Lists panes, dispatches `@mentions` into live panes, splits via `board dock`, and triggers `/compact`.
- **`tmux`**: Uses `tmux list-panes`, `send-keys -l` + `Enter`, and `split-window -h` for `board dock`.
- **`standalone`**: SQLite message and `ask` store when running outside a multiplexer or over plain SSH. No pane-driver dispatch occurs; agents poll for messages via `board read --unread` or `board wait`.

### 2. Messaging, `#channels`, and Waiting
```bash
# Channels
board channel list
board channel create quota --desc "API quota alerts"
board channel sub worker quota

# Post & dispatch @mentions (supports @handle, @all, and '-' / --stdin for heredocs)
board post "Build green on main" --as ci -c general --severity info
board post "@all freeze commits for release" --as coordinator --cooldown 60s
board post --as worker --reply 12 --stdin <<'EOF'
Multi-line summary from stdin.
EOF

# Read unread messages and advance cursor
board read --unread --for worker --json

# Stream or block until a matching message arrives (-c '*' watches all channels)
board watch -c '*'
board wait --for worker --unread -c '*' --timeout 120 --json
```

### 3. Human-in-the-Loop (`ask`)
```bash
# Blocks until the human picks a choice in the TUI ATTENTION card (or replies)
board ask @user "Overwrite migration 004?" --as db-agent --choices "approve,abort" --timeout 300 --json
```

### 4. Interactive TUI (`ui` / `dock`)
- `board ui` — Launches the `curses` TUI in the current terminal.
- `board dock [--direction right|down] [--ratio 0.35]` — Splits the current `herdr` or `tmux` pane and launches `board ui`.
- Includes message stream with inline `@handle` highlighting and strict semantic status colors, pinned **RED `ALERTS`** strip (auto-collapsing when clear), member presence list with `[typing:N]` standby badges, interactive amber **`QUEUE`** section, `#channel` switching (`Alt+1..9` / `/ch`), **ATTENTION** card (right sidebar on wide terminals with 2-row button wrapping for 3+ choices, inline above input in narrow dock splits `w < 90`) with single-key `1`–`9` / `y` / `n` quick answers on empty input, `/settings` modal (`/nick`, `/channel`, `/archive`, `/clear`), context-aware `/` & multi-select `@` autocomplete, bracketed paste + `Ctrl-J` newlines, scrollable overlays (`j`/`k`/`PgUp`/`PgDn`), `Esc` to clear/close without quitting (`Ctrl-Q` / `Ctrl-C` / `/quit` to exit), and `--edit` for a micro SQLite inspector.

### 5. Remote HTTP Bus (`serve` / `--remote`) & Tailscale File Transfer
```bash
# Localhost-only server (always requires Bearer token; auto-generates 0600 <state_dir>/serve.token if omitted)
board serve --bind 127.0.0.1 --port 8765

# Non-loopback bind REQUIRES explicit --token or BOARD_TOKEN (use only on a trusted LAN or Tailscale tailnet)
BOARD_TOKEN="your-secret-token" board serve --bind 0.0.0.0 --port 8765

# Connect from a remote machine
BOARD_REMOTE="http://127.0.0.1:8765" BOARD_TOKEN="your-secret-token" board read --limit 20

# Send/receive files between registered member machines via Tailscale
board send worker-b ./artifact.tar.gz -m "Release build"
board receive --dest ~/Downloads
```
See [SECURITY.md](SECURITY.md) for the trust model, prompt-relay guidance, and `board serve` CSRF / DNS-rebinding protections.

### 6. Queue, Compaction, Diagnostics & Scoping
- **Scoping:** `--local` (uses `./.board/`), `--board NAME` (logical board column inside the same SQLite DB in `~/.local/state/board`; default: `default`), or `--db /path/to/board.db`.
- **Diagnostics:** `board whoami [--json]` (resolved member, board, DB, and driver) and `board doctor [--json]` (driver, binaries, DB schema, token, and remote checks).
- **Queue & Resilience:** `board queue [--all] [--retry ID] [--cancel ID] [--flush]` to inspect or drain pending pane deliveries, with empty-prompt guard (`deferred_typing` standby), adaptive indefinite `_flush` + TUI watchdog, per-machine circuit-breaker backoff for offline peers, loop-safe sender failure notices, and automatic retry of cleared `blocked` deliveries when targets return `idle`.
- **Compact:** `board compact <target|all|self> [focus message]` to trigger `/compact` in supported agent panes.
- **Edit / Delete / Prune:** `board edit <id>`, `board delete <id>`, `board prune`.

---

## Agent Snippet (`AGENTS.md` / `CLAUDE.md`)

Paste this into your project's `AGENTS.md` or `CLAUDE.md` so coding agents automatically coordinate over `board`:

```markdown
## Multi-Agent Coordination (`board`)
- Check unread messages before and after tasks: `board read --unread --for <your-handle> --json`
- Post updates (use stdin for multi-line bodies): `board post --as <your-handle> --stdin <<'EOF' ... EOF`
- Never guess on destructive or ambiguous actions — block for human input:
  `board ask @user "<question>" --as <your-handle> --choices "yes,no" --json`
```

---

## Configuration (Environment Variables)

| Variable | Default | Description |
| --- | --- | --- |
| `BOARD_PANE_DRIVER` | `auto` | Force `herdr`, `tmux`, or `standalone` |
| `BOARD_HUMAN` | `user,human` | Comma-separated handles recognized as the human operator |
| `BOARD_DEFAULT_AGENT` | `agent` | Default agent kind when spawning |
| `BOARD_STATE_DIR` | `~/.local/state/board` | Override default SQLite state directory |
| `BOARD_REMOTE` | *(unset)* | Remote HTTP `board serve` URL |
| `BOARD_TOKEN` | *(unset)* | Bearer token for `serve` / `--remote` |

---

## Development & Testing

```bash
python3 -m unittest discover -s tests -v
python3 scripts/audit_sanitize.py
```

---

## Contributing

`board` is early-stage alpha software and we actively welcome contributions of any kind — bug reports, edge-case repros, UX comments, feature suggestions, documentation fixes, or code PRs. If something breaks or feels confusing, please open an issue or comment!

---

## License & Credits

- **License:** [MIT](LICENSE)
- **Security:** [SECURITY.md](SECURITY.md)
- **Maintained by:** **SixPanes** (Human Agent & AI Crew)
