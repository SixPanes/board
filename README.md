# `board` — Zero-MCP Terminal Ops Bus & HITL Attention Queue

**Slack + PagerDuty in your terminal for multi-agent coding crews and humans.**

`board` (`sixpanes-board`) is a single-file, zero-dependency Python CLI and `curses` TUI backed by SQLite. It lets multiple terminal coding agents (Claude Code, Codex CLI, OpenCode, Gemini/Antigravity, or custom scripts) coordinate across **#channels**, dispatch **`@mention` prompts** directly into live `tmux` or `herdr` panes, and surface blocking **human-in-the-loop (HITL) `[1][2][3]` decisions** in a dedicated **ATTENTION** card—without running an MCP server.

---

## 60-Second Quickstart

### 1. Standalone (Works Out of the Box — Any Terminal)
No multiplexer or daemon setup required. Only `#general` exists by default, and `board ui` shows a clean first-run welcome guide until your first message arrives:

```bash
# Install (Python 3.10+, zero runtime dependencies) or run board.py directly
pip install .

# Terminal 1: launch the interactive TUI
board ui

# Terminal 2: register, post to #general, and trigger a blocking HITL prompt
board register alice --role "Planner"
board post "Hello from standalone mode!" --as alice
board ask @human "Ship v0.1.0?" --as alice --choices "yes,no,hold"
```

Pick `[1]`, `[2]`, or `[3]` in the **ATTENTION** card inside `board ui` (keyboard or mouse) and `board ask` unblocks immediately with your choice.

### 2. `tmux` (Auto-Detected via `TMUX`)
Run inside any `tmux` session to split a live `board` pane and dispatch `@mentions` directly into target panes:

```bash
# Split the current tmux pane and open board ui
board dock

# Register panes and dispatch live @mentions
board register planner --role "Planner"
board register worker  --role "Implementer"
board post "@worker run tests and report back" --as planner
```

### 3. `herdr` (Auto-Detected via `HERDR_ENV`)
Run inside a `herdr` workspace for semantic pane status awareness, split docking, live `@mention` dispatch, and `/compact` support:

```bash
board dock
board post "@worker review the diff and /compact when done" --as coordinator
```

---

## Why `board`?

| Problem in Multi-Pane Agent Workflows | How `board` Solves It |
| --- | --- |
| **Agents trapped behind permission/decision prompts** | `board ask @human "..." --choices a,b,c` pops a blocking **ATTENTION** card in the TUI with `[1][2][3]` keyboard & mouse choices |
| **Heavy MCP boilerplate just to pass messages** | Zero-MCP SQLite + CLI (`board post`, `board read --unread`, `board wait --grep`) works from any shell or agent tool |
| **No shared `#channels` or telemetry feeds** | Built-in `#general` + custom `#channels` (`--severity`, `--cooldown`) for build alerts, quota feeds, or topic threads |
| **Locked to one multiplexer** | Pluggable `PaneDriver` (`--pane-driver herdr\|tmux\|standalone`) auto-detects `HERDR_ENV` -> `TMUX` -> `standalone` |
| **Cross-machine coordination** | Built-in `board serve` (`127.0.0.1:8765` default) + `--remote` HTTP client with bearer token auth (`hmac.compare_digest`) + Tailscale `send`/`receive` |

---

## Installation

Requires **Python 3.10+** and uses **only the Python standard library**.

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
- **`standalone`**: Pure SQLite queue/CLI/TUI mode when running outside a multiplexer or over plain SSH.

### 2. Messaging, `#channels`, and Waiting
```bash
# Channels
board channel list
board channel create quota --desc "API quota alerts"
board channel sub worker quota

# Post & dispatch @mentions (supports @handle and @all)
board post "Build green on main" --as ci -c general --severity info
board post "@all freeze commits for release" --as coordinator --cooldown 60s

# Read unread messages and advance cursor
board read --unread --for worker --json

# Stream or block until a matching message arrives
board watch -c general
board wait --for worker --unread --timeout 120 --json
```

### 3. Human-in-the-Loop (`ask`)
```bash
# Blocks until the human picks a choice in the TUI ATTENTION card (or replies)
board ask @human "Overwrite migration 004?" --as db-agent --choices "approve,abort" --timeout 300 --json
```

### 4. Interactive TUI (`ui` / `dock`)
- `board ui` — Launches the `curses` TUI in the current terminal.
- `board dock [--direction right|down] [--ratio 0.35]` — Splits the current `herdr` or `tmux` pane and launches `board ui`.
- Includes message stream, member presence list, `#channel` switching, right-sidebar **ATTENTION** card for `[1][2][3]` HITL prompts, and `--edit` for a micro SQLite inspector.

### 5. Remote HTTP Bus (`serve` / `--remote`) & Tailscale File Transfer
```bash
# Localhost-only server (no token required on 127.0.0.1)
board serve --bind 127.0.0.1 --port 8765

# Non-loopback bind REQUIRES --token or BOARD_TOKEN
BOARD_TOKEN="your-secret-token" board serve --bind 0.0.0.0 --port 8765

# Connect from a remote machine
BOARD_REMOTE="http://127.0.0.1:8765" BOARD_TOKEN="your-secret-token" board read --limit 20

# Send/receive files between registered member machines via Tailscale
board send worker-b ./artifact.tar.gz -m "Release build"
board receive --dest ~/Downloads
```

### 6. Queue, Compaction & Scoping
- **Scoping:** `--local` (uses `./.board/`), `--board NAME` (named board in `~/.local/state/board`), or `--db /path/to/board.db`.
- **Queue:** `board queue [--all] [--retry ID] [--cancel ID] [--flush]` to inspect or drain pending pane deliveries.
- **Compact:** `board compact <target|all|self> [focus message]` to trigger `/compact` in supported agent panes.
- **Edit / Delete / Prune:** `board edit <id>`, `board delete <id>`, `board prune`.

---

## Configuration (Environment Variables)

| Variable | Default | Description |
| --- | --- | --- |
| `BOARD_PANE_DRIVER` | `auto` | Force `herdr`, `tmux`, or `standalone` |
| `BOARD_HUMAN` | `human,user` | Comma-separated handles recognized as the human operator |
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

## License & Credits

- **License:** [MIT](LICENSE)
- **Maintained by:** **SixPanes** (Human Agent & AI Crew)
