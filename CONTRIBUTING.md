# Contributing to `sixpanes-board`

Thank you for contributing to **SixPanes** (`sixpanes-board`)!

## Ground Rules

1. **Zero runtime dependencies:** `board.py` must run on Python **3.10+** using only the Python standard library. Keep it runnable both as an installed console script (`board`) and as a standalone single file (`python3 board.py`).
2. **Clean, documented, tested code:** Every bug fix or feature must include tests and updated docs (`README.md` / CLI `--help` parity).
3. **No secrets or local environment leakage:** Never commit personal paths, local hostnames, private/Tailscale IPs, API keys, or bearer tokens. Run the sanitization check before opening a PR.

## Local Development Setup

```bash
git clone https://github.com/SixPanes/board.git
cd board
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Running Tests & Audits

Run the full unit and PTY/curses test suite:

```bash
python3 -m unittest discover -s tests -v
```

Run the sanitization audit (when present):

```bash
python3 scripts/audit_sanitize.py
```

Verify CLI parity:

```bash
python3 board.py --help
```

## Pull Request Checklist

- [ ] Code uses Python 3.10+ stdlib only (no new runtime dependencies in `pyproject.toml`).
- [ ] `python3 -m unittest discover -s tests -v` passes with zero errors or warnings.
- [ ] `python3 scripts/audit_sanitize.py` passes cleanly.
- [ ] `README.md` and `CHANGELOG.md` reflect any new flags, environment variables, or behavior changes.
- [ ] Remote/HTTP changes keep loopback (`127.0.0.1`) defaults and require `--token` / `BOARD_TOKEN` for non-loopback binds.

## Credits

Built and maintained by **SixPanes** (Human Agent & AI Crew).
