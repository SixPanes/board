#!/usr/bin/env python3
"""board - Local SQLite multi-agent message board, dispatcher, and TUI."""

from __future__ import annotations

import argparse
import curses
import datetime
import fcntl
import hmac
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional, Protocol

__version__ = "0.1.3"

MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([a-zA-Z][a-zA-Z0-9_-]*)")
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
VALID_HERDR_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

SLASH_COMMANDS: list[tuple[str, str]] = [
    ("/ch", "Switch or list channels (/ch [name])"),
    ("/to", "Toggle sticky @target recipients"),
    ("/y", "Answer pending ask with yes"),
    ("/n", "Answer pending ask with no"),
    ("/r", "Reply to pending attention (/r <text>)"),
    ("/ok", "Dismiss pending attention"),
    ("/dismiss", "Dismiss pending attention"),
    ("/compact", "Compact agent (/compact <target|all|self> [msg])"),
    ("/focus", "Focus target agent pane"),
    ("/peek", "Read recent output from target agent"),
    ("/spawn", "Split & start a new agent (/spawn name [kind])"),
    ("/queue", "Inspect delivery queue"),
    ("/edit", "Open SQLite viewer/editor"),
    ("/roster", "Toggle live roster sidebar (Ctrl-R)"),
    ("/sync", "Sync members with live pane driver agents"),
    ("/board", "Switch active board (/board name)"),
    ("/settings", "Manage handle, boards, channels & maintenance"),
    ("/nick", "Change your handle (/nick <handle>)"),
    ("/channel", "Switch or create channel (/channel <name>)"),
    ("/archive", "Snapshot DB + export JSONL (/archive [prune])"),
    ("/clear", "Clear active channel (/clear confirm)"),
    ("/help", "Show keybindings & commands"),
    ("/quit", "Exit board TUI"),
]

STATUS_GLYPHS = {
    "idle": "●",
    "done": "●",
    "working": "◐",
    "blocked": "▲",
    "standby": "✎",
    "deferred_typing": "✎",
    "unknown": "◌",
    "offline": "○",
}


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def sanitize_message_body(text: str) -> str:
    """Strip ANSI escape sequences and C0/C1 control chars while preserving newlines."""
    cleaned = strip_ansi(text.replace("\r\n", "\n").replace("\r", "\n"))
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", "", cleaned)


def char_width(ch: str) -> int:
    if not ch or ch == "\n":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def str_width(text: str) -> int:
    return sum(char_width(c) for c in text)


def trunc_width(text: str, max_w: int) -> str:
    """Truncate text to fit within max_w display columns (wide-char safe)."""
    if max_w <= 0:
        return ""
    out: list[str] = []
    cur_w = 0
    for ch in text:
        cw = char_width(ch)
        if cur_w + cw > max_w:
            break
        out.append(ch)
        cur_w += cw
    return "".join(out)


_ERR_MARKERS = (
    "failed",
    "error",
    "unreachable",
    "circuit open",
    "circuit-open",
    "unavailable",
    "refused",
    "timed out",
    "timeout",
    "offline",
)
_WARN_MARKERS = (
    "deferred_typing",
    "deferred",
    "standby",
    "unsent input",
    "unsent draft",
    "retrying",
    "retry",
    "backoff",
    "warning",
    "warn",
    "blocked",
    "queued",
)
_OK_MARKERS = (
    "delivered",
    ":sent",
    ": sent",
    "-> sent",
    "ok",
    "✓",
)


def delivery_severity(status: str, last_error: Optional[str] = None) -> str:
    """Map a delivery status + optional error to strict semantic severity: err | warn | ok | dim."""
    st = (status or "").strip().lower()
    err = (last_error or "").strip().lower()
    if st == "failed" or any(m in err for m in ("circuit open", "circuit-open", "unreachable", "failed", "error", "unavailable", "refused", "timed out")):
        return "err"
    if st in ("deferred_typing", "blocked", "queued", "standby", "retry", "retrying") or any(
        m in err for m in ("unsent input", "unsent draft", "standby", "deferred", "retry", "blocked")
    ):
        return "warn"
    if st in ("sent", "delivered", "ok"):
        return "ok"
    return "dim"


def chat_line_severity(text: str, msg_severity: str = "info", kind: str = "post") -> str:
    """Classify a chat/system/status line into strict semantic severity: err | warn | ok | normal.

    Warnings, deferred/standby states, retries, and errors are NEVER classified as 'ok' (green).
    """
    sev = (msg_severity or "info").strip().lower()
    knd = (kind or "post").strip().lower()
    low = (text or "").lower()

    if sev in ("alert", "error", "err"):
        return "err"
    if sev in ("warn", "warning"):
        return "warn"

    is_status_line = knd in ("system", "status", "delivery", "notice") or low.lstrip().startswith(("-> @", "posted #", "flushed:", "retried #"))
    if not is_status_line:
        return "normal"

    if any(m in low for m in _ERR_MARKERS):
        return "err"
    if any(m in low for m in _WARN_MARKERS):
        return "warn"
    if any(m in low for m in _OK_MARKERS):
        return "ok"
    return "normal"


def compute_sidebar_alerts(
    members: list[dict[str, Any]],
    pending: list[dict[str, Any]],
    circuit_open_machines: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """Aggregate deduplicated active sidebar alerts (red 'err' first, then amber 'warn').

    Returns an empty list when no active issues exist so the sidebar ALERTS strip auto-collapses.
    """
    if circuit_open_machines is None:
        circuit_open_machines = {
            m.get("machine")
            for m in members
            if m.get("machine") and HerdrDriver.is_circuit_open(str(m["machine"]))
        }
    member_machine = {m["name"]: m.get("machine") for m in members if m.get("name")}

    # Aggregate counts per (target, kind)
    buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def _bump(severity: str, target: str, kind: str, label_tpl: str) -> None:
        key = (target, kind)
        rec = buckets.get(key)
        if rec is None:
            buckets[key] = {
                "severity": severity,
                "target": target,
                "kind": kind,
                "count": 1,
                "label_tpl": label_tpl,
            }
        else:
            rec["count"] += 1

    for d in pending:
        tgt = str(d.get("target_name") or d.get("target") or "?")
        st = (d.get("status") or "").strip().lower()
        err = (d.get("last_error") or "").strip().lower()
        attempts = int(d.get("attempts") or 0)
        mach = member_machine.get(tgt)

        if st == "failed":
            if any(m in err for m in ("circuit open", "circuit-open", "unreachable", "offline", "timed out", "refused")):
                _bump("err", tgt, "unreachable", "✖ @{target} unreachable ({count})")
            else:
                _bump("err", tgt, "failed", "✖ @{target} failed ({count})")
        elif mach and mach in circuit_open_machines and st in ("queued", "blocked", "deferred_typing"):
            _bump("err", tgt, "unreachable", "✖ @{target} unreachable ({count})")
        elif st == "blocked":
            _bump("err", tgt, "blocked", "✖ @{target} blocked ({count})")
        elif st == "deferred_typing":
            _bump("warn", tgt, "unsent_draft", "⚠ @{target} unsent draft ({count})")
        elif st == "queued" and (attempts > 0 or "retry" in err or "backoff" in err):
            _bump("warn", tgt, "retry", "⚠ @{target} retrying ({count})")

    alerts: list[dict[str, Any]] = []
    for rec in buckets.values():
        alerts.append(
            {
                "severity": rec["severity"],
                "target": rec["target"],
                "kind": rec["kind"],
                "count": rec["count"],
                "label": rec["label_tpl"].format(target=rec["target"], count=rec["count"]),
            }
        )

    sev_rank = {"err": 0, "warn": 1}
    alerts.sort(key=lambda a: (sev_rank.get(a["severity"], 9), a["target"].lower(), a["kind"]))
    return alerts


def wrap_line_by_width(text: str, max_w: int) -> list[str]:
    """Word-wrap a single line (no newlines) to fit within max_w display columns."""
    max_w = max(1, max_w)
    if not text:
        return [""]
    out: list[str] = []
    cur = ""
    cur_w = 0
    for tok in re.findall(r"\S+|\s+", text):
        tw = str_width(tok)
        if cur and cur_w + tw > max_w:
            out.append(cur.rstrip())
            cur = ""
            cur_w = 0
            if tok.isspace():
                continue
        if tw <= max_w:
            cur += tok
            cur_w += tw
        else:
            for ch in tok:
                cw = char_width(ch)
                if cur and cur_w + cw > max_w:
                    out.append(cur)
                    cur = ""
                    cur_w = 0
                cur += ch
                cur_w += cw
    if cur or not out:
        out.append(cur.rstrip() if cur.strip() else cur)
    return out


def fmt_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def fmt_dt(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def extract_mentions(body: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in MENTION_RE.finditer(body):
        tok = m.group(1).lower()
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def sanitize_handle(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")
    if not s or not s[0].isalpha():
        s = f"a-{s}" if s else "agent"
    return s[:32]


def resolve_storage_paths(local: bool, db_path: Optional[str]) -> tuple[Path, Path]:
    """Return (state_dir, db_file)."""
    if db_path:
        p = Path(db_path).expanduser().resolve()
        return p.parent, p
    env_dir = os.environ.get("BOARD_STATE_DIR")
    if env_dir and not local:
        d = Path(env_dir).expanduser().resolve()
        return d, d / "board.db"
    if local:
        d = Path.cwd() / ".board"
        return d, d / "board.db"
    d = Path.home() / ".local" / "state" / "board"
    return d, d / "board.db"


class BoardStore:
    """SQLite WAL store with automatic events.jsonl and state.json mirroring."""

    def __init__(self, state_dir: Path, db_file: Path, board_name: str = "default") -> None:
        self.state_dir = state_dir
        self.db_file = db_file
        self.board_name = board_name
        self.events_file = state_dir / "events.jsonl"
        self.state_file = state_dir / "state.json"
        self.lock_file = state_dir / "pump.lock"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_file), timeout=5.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS members (
                name TEXT PRIMARY KEY,
                board TEXT NOT NULL DEFAULT 'default',
                pane_id TEXT,
                machine TEXT,
                agent_kind TEXT,
                herdr_name TEXT,
                role TEXT,
                cwd TEXT,
                session_id TEXT,
                status TEXT NOT NULL DEFAULT 'idle',
                registered_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                last_read_id INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS channels (
                name TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_subs (
                channel TEXT NOT NULL,
                member_name TEXT NOT NULL,
                last_read_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (channel, member_name)
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                board TEXT NOT NULL DEFAULT 'default',
                channel TEXT NOT NULL DEFAULT 'general',
                ts REAL NOT NULL,
                sender TEXT NOT NULL,
                body TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'post',
                severity TEXT NOT NULL DEFAULT 'info',
                reply_to INTEGER,
                mentions_json TEXT NOT NULL DEFAULT '[]',
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                target_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS dismissed_attentions (
                board TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                dismissed_at REAL NOT NULL,
                PRIMARY KEY (board, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_messages_board_id ON messages(board, id);
            CREATE INDEX IF NOT EXISTS idx_deliveries_status ON deliveries(status, target_name);
            CREATE INDEX IF NOT EXISTS idx_deliveries_msg_id ON deliveries(message_id);
            """
        )
        ver = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if ver < 1:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "channel" not in cols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN channel TEXT NOT NULL DEFAULT 'general'")
            if "severity" not in cols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN severity TEXT NOT NULL DEFAULT 'info'")
            if "meta_json" not in cols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(board, channel, id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_msg_id ON deliveries(message_id)")
            self.conn.execute("PRAGMA user_version = 1")
        else:
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(board, channel, id)")
        self.conn.execute(
            "INSERT OR IGNORE INTO channels (name, description, created_at) VALUES ('general', 'Main board feed', ?)",
            (time.time(),),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def data_version(self) -> int:
        row = self.conn.execute("PRAGMA data_version").fetchone()
        return int(row[0]) if row else 0

    def _append_event(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
        try:
            if self.events_file.exists() and self.events_file.stat().st_size >= 5 * 1024 * 1024:
                rotated = self.events_file.with_name("events.jsonl.1")
                os.replace(self.events_file, rotated)
            with open(self.events_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _scrub_events_for_message(self, msg_id: int) -> None:
        for path in (self.events_file, self.events_file.with_name("events.jsonl.1")):
            if not path.exists():
                continue
            tmp = path.with_suffix(".jsonl.tmp")
            try:
                kept: list[str] = []
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for raw in f:
                        s = raw.strip()
                        if not s:
                            continue
                        try:
                            ev = json.loads(s)
                        except json.JSONDecodeError:
                            kept.append(raw)
                            continue
                        if ev.get("id") == msg_id or (isinstance(ev.get("message"), dict) and ev["message"].get("id") == msg_id):
                            continue
                        kept.append(raw)
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(kept)
                os.replace(tmp, path)
            except OSError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    def sync_state_snapshot(self) -> None:
        members = [dict(r) for r in self.list_members()]
        messages = [dict(r) for r in self.read_messages(limit=25)]
        pending = [dict(r) for r in self.list_deliveries(include_all=False)]
        snap = {
            "board": self.board_name,
            "updated_at": time.time(),
            "members": members,
            "recent_messages": messages,
            "pending_deliveries": pending,
        }
        tmp = self.state_file.with_suffix(".json.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    # --- Members ---
    def register_member(
        self,
        name: str,
        pane_id: Optional[str] = None,
        machine: Optional[str] = None,
        agent_kind: Optional[str] = None,
        herdr_name: Optional[str] = None,
        role: Optional[str] = None,
        cwd: Optional[str] = None,
        session_id: Optional[str] = None,
        status: str = "idle",
    ) -> dict[str, Any]:
        now = time.time()
        existing = self.get_member(name)
        reg_at = existing["registered_at"] if existing else now
        last_read = existing["last_read_id"] if existing else 0
        self.conn.execute(
            """
            INSERT INTO members (
                name, board, pane_id, machine, agent_kind, herdr_name, role, cwd,
                session_id, status, registered_at, last_seen_at, last_read_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                board=excluded.board,
                pane_id=COALESCE(excluded.pane_id, members.pane_id),
                machine=COALESCE(excluded.machine, members.machine),
                agent_kind=COALESCE(excluded.agent_kind, members.agent_kind),
                herdr_name=COALESCE(excluded.herdr_name, members.herdr_name),
                role=COALESCE(excluded.role, members.role),
                cwd=COALESCE(excluded.cwd, members.cwd),
                session_id=COALESCE(excluded.session_id, members.session_id),
                status=excluded.status,
                last_seen_at=excluded.last_seen_at
            """,
            (
                name,
                self.board_name,
                pane_id,
                machine,
                agent_kind,
                herdr_name,
                role,
                cwd,
                session_id,
                status,
                reg_at,
                now,
                last_read,
            ),
        )
        self.conn.commit()
        rec = self.get_member(name)
        assert rec is not None
        self._append_event({"type": "member_register", "ts": now, "board": self.board_name, "member": rec})
        self.sync_state_snapshot()
        return rec

    def unregister_member(self, name: str) -> bool:
        cur = self.conn.execute("DELETE FROM members WHERE name = ?", (name,))
        self.conn.commit()
        if cur.rowcount > 0:
            self._append_event({"type": "member_unregister", "ts": time.time(), "board": self.board_name, "name": name})
            self.sync_state_snapshot()
            return True
        return False

    def get_member(self, name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM members WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def find_member_by_pane(self, pane_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM members WHERE pane_id = ? AND board = ? ORDER BY last_seen_at DESC LIMIT 1",
            (pane_id, self.board_name),
        ).fetchone()
        if row:
            return dict(row)
        row = self.conn.execute(
            "SELECT * FROM members WHERE pane_id = ? ORDER BY last_seen_at DESC LIMIT 1",
            (pane_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_members(self, all_boards: bool = False) -> list[dict[str, Any]]:
        if all_boards:
            rows = self.conn.execute("SELECT * FROM members ORDER BY name ASC").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM members WHERE board = ? ORDER BY name ASC",
                (self.board_name,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_member_status(
        self,
        name: str,
        status: str,
        agent_kind: Optional[str] = None,
        herdr_name: Optional[str] = None,
        cwd: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        now = time.time()
        self.conn.execute(
            """
            UPDATE members SET
                status = ?,
                agent_kind = COALESCE(?, agent_kind),
                herdr_name = COALESCE(?, herdr_name),
                cwd = COALESCE(?, cwd),
                session_id = COALESCE(?, session_id),
                last_seen_at = ?
            WHERE name = ?
            """,
            (status, agent_kind, herdr_name, cwd, session_id, now, name),
        )
        self.conn.commit()

    def get_last_read(self, name: str, channel: str = "general") -> int:
        if channel and channel != "*":
            ch = self.normalize_channel(channel)
            row = self.conn.execute(
                "SELECT last_read_id FROM channel_subs WHERE channel = ? AND member_name = ?",
                (ch, name),
            ).fetchone()
            if row is not None:
                return int(row["last_read_id"])
        m = self.get_member(name)
        return int(m["last_read_id"]) if m else 0

    def advance_last_read(self, name: str, msg_id: int, channel: Optional[str] = None) -> None:
        if channel and channel != "*":
            ch = self.normalize_channel(channel)
            self.create_channel(ch)
            self.conn.execute(
                """
                INSERT INTO channel_subs (channel, member_name, last_read_id)
                VALUES (?, ?, ?)
                ON CONFLICT(channel, member_name) DO UPDATE SET
                    last_read_id = MAX(channel_subs.last_read_id, excluded.last_read_id)
                """,
                (ch, name, msg_id),
            )
            self.conn.commit()
            return
        self.conn.execute(
            "UPDATE members SET last_read_id = MAX(last_read_id, ?) WHERE name = ?",
            (msg_id, name),
        )
        self.conn.commit()

    # --- Messages ---
    @staticmethod
    def normalize_channel(name: Optional[str]) -> str:
        if not name:
            return "general"
        ch = name.strip().lstrip("#").lower()
        return ch or "general"

    def create_channel(self, name: str, description: str = "") -> dict[str, Any]:
        ch = self.normalize_channel(name)
        now = time.time()
        self.conn.execute(
            "INSERT OR IGNORE INTO channels (name, description, created_at) VALUES (?, ?, ?)",
            (ch, description, now),
        )
        if description:
            self.conn.execute("UPDATE channels SET description = ? WHERE name = ?", (description, ch))
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM channels WHERE name = ?", (ch,)).fetchone()
        return dict(row) if row else {"name": ch, "description": description, "created_at": now}

    def list_channels(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT c.name, c.description, c.created_at,
                   (SELECT COUNT(*) FROM channel_subs s WHERE s.channel = c.name) AS sub_count,
                   (SELECT COUNT(*) FROM messages m WHERE m.board = ? AND m.channel = c.name) AS msg_count
            FROM channels c
            ORDER BY CASE WHEN c.name = 'general' THEN 0 ELSE 1 END, c.name ASC
            """,
            (self.board_name,),
        ).fetchall()
        return [dict(r) for r in rows]

    def subscribe_channel(self, channel: str, member_name: str) -> dict[str, Any]:
        ch = self.normalize_channel(channel)
        self.create_channel(ch)
        m_name = member_name.strip().lstrip("@")
        self.conn.execute(
            "INSERT OR IGNORE INTO channel_subs (channel, member_name, last_read_id) VALUES (?, ?, 0)",
            (ch, m_name),
        )
        self.conn.commit()
        return {"channel": ch, "member_name": m_name}

    def unsubscribe_channel(self, channel: str, member_name: str) -> bool:
        ch = self.normalize_channel(channel)
        m_name = member_name.strip().lstrip("@")
        cur = self.conn.execute(
            "DELETE FROM channel_subs WHERE channel = ? AND member_name = ?",
            (ch, m_name),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def list_channel_subs(self, channel: str) -> list[str]:
        ch = self.normalize_channel(channel)
        rows = self.conn.execute(
            "SELECT member_name FROM channel_subs WHERE channel = ? ORDER BY member_name ASC",
            (ch,),
        ).fetchall()
        return [str(r["member_name"]) for r in rows]

    def post_message(
        self,
        sender: str,
        body: str,
        kind: str = "post",
        reply_to: Optional[int] = None,
        mentions: Optional[list[str]] = None,
        channel: str = "general",
        severity: str = "info",
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        ch = self.normalize_channel(channel)
        sev = (severity or "info").lower()
        if sev not in ("info", "warn", "alert", "decision"):
            sev = "info"
        clean_body = sanitize_message_body(body)
        self.create_channel(ch)
        m_list = [t.lower() for t in mentions] if mentions is not None else extract_mentions(clean_body)
        m_json = json.dumps(m_list)
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        cur = self.conn.execute(
            """
            INSERT INTO messages (board, channel, ts, sender, body, kind, severity, reply_to, mentions_json, meta_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (self.board_name, ch, now, sender, clean_body, kind, sev, reply_to, m_json, meta_json),
        )
        self.conn.commit()
        msg_id = cur.lastrowid
        assert msg_id is not None
        msg = self.get_message(msg_id)
        assert msg is not None
        self._append_event({"type": "message_post", "ts": now, "board": self.board_name, "message": msg})
        self.sync_state_snapshot()
        return msg

    def dismiss_attention(self, msg_id: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO dismissed_attentions (board, message_id, dismissed_at) VALUES (?, ?, ?)",
            (self.board_name, msg_id, time.time()),
        )
        self.conn.commit()

    def list_open_attentions(self, channel: Optional[str] = "general") -> list[dict[str, Any]]:
        """Return unanswered asks (and recent unanswered @human mentions) in FIFO order."""
        clauses = ["m.board = ?"]
        params: list[Any] = [self.board_name]
        if channel and channel != "*":
            clauses.append("m.channel = ?")
            params.append(self.normalize_channel(channel))
        where = " AND ".join(clauses)
        ask_rows = self.conn.execute(
            f"""
            SELECT m.* FROM messages m
            WHERE {where}
              AND m.kind = 'ask'
              AND NOT EXISTS (
                  SELECT 1 FROM messages r
                  WHERE r.board = m.board AND r.reply_to = m.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dismissed_attentions d
                  WHERE d.board = m.board AND d.message_id = m.id
              )
            ORDER BY m.id ASC
            """,
            params,
        ).fetchall()
        asks = [dict(r) for r in ask_rows]
        if asks:
            return asks
        human_handles = get_human_handles()
        cand_rows = self.conn.execute(
            f"""
            SELECT m.* FROM messages m
            WHERE {where}
              AND m.kind NOT IN ('ask', 'ask_expired', 'hitl_reply')
              AND NOT EXISTS (
                  SELECT 1 FROM messages r
                  WHERE r.board = m.board AND r.reply_to = m.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dismissed_attentions d
                  WHERE d.board = m.board AND d.message_id = m.id
              )
            ORDER BY m.id DESC LIMIT 50
            """,
            params,
        ).fetchall()
        mentions_out: list[dict[str, Any]] = []
        for r in reversed(cand_rows):
            mentions = json.loads(r["mentions_json"] or "[]")
            if any(str(t).lower() in human_handles for t in mentions):
                mentions_out.append(dict(r))
        return mentions_out

    def board_has_activity(self, board_name: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM messages WHERE board = ? LIMIT 1",
            (board_name,),
        ).fetchone()
        if row is not None:
            return True
        row2 = self.conn.execute(
            "SELECT 1 FROM members WHERE board = ? LIMIT 1",
            (board_name,),
        ).fetchone()
        return row2 is not None

    def get_message(self, msg_id: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return dict(row) if row else None

    def max_message_id(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM messages WHERE board = ?",
            (self.board_name,),
        ).fetchone()
        return int(row["max_id"]) if row else 0

    def read_messages(
        self,
        limit: int = 10,
        since_id: Optional[int] = None,
        all_boards: bool = False,
        channel: Optional[str] = "general",
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if not all_boards:
            clauses.append("board = ?")
            params.append(self.board_name)
        if channel and channel != "*":
            clauses.append("channel = ?")
            params.append(self.normalize_channel(channel))
        if since_id is not None:
            clauses.append("id > ?")
            params.append(since_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if since_id is not None and limit <= 0:
            rows = self.conn.execute(f"SELECT * FROM messages {where} ORDER BY id ASC", params).fetchall()
            return [dict(r) for r in rows]
        rows = self.conn.execute(
            f"SELECT * FROM (SELECT * FROM messages {where} ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
            [*params, max(1, limit)],
        ).fetchall()
        return [dict(r) for r in rows]

    def edit_message(self, msg_id: int, new_body: str) -> Optional[dict[str, Any]]:
        clean_body = sanitize_message_body(new_body)
        m_json = json.dumps(extract_mentions(clean_body))
        cur = self.conn.execute(
            "UPDATE messages SET body = ?, mentions_json = ? WHERE id = ?",
            (clean_body, m_json, msg_id),
        )
        self.conn.commit()
        if cur.rowcount == 0:
            return None
        msg = self.get_message(msg_id)
        self._append_event({"type": "message_edit", "ts": time.time(), "board": self.board_name, "message": msg})
        self.sync_state_snapshot()
        return msg

    def latest_channel_ts(self, channel: str) -> Optional[float]:
        ch = self.normalize_channel(channel)
        row = self.conn.execute(
            "SELECT MAX(ts) AS max_ts FROM messages WHERE board = ? AND channel = ?",
            (self.board_name, ch),
        ).fetchone()
        return float(row["max_ts"]) if row and row["max_ts"] is not None else None

    def prune_messages(
        self,
        keep: int = 500,
        days: Optional[float] = None,
        older_than_secs: Optional[float] = None,
        channel: Optional[str] = None,
        archive_path: Optional[str] = None,
    ) -> int:
        """Delete old messages (and their deliveries) beyond keep count or age, with optional JSONL archive."""
        ch_filter = self.normalize_channel(channel) if channel else None
        cutoff: Optional[float] = None
        if older_than_secs is not None and older_than_secs > 0:
            cutoff = time.time() - older_than_secs
        elif days is not None and days > 0:
            cutoff = time.time() - (days * 86400.0)

        to_delete: list[dict[str, Any]] = []
        if cutoff is not None:
            if ch_filter:
                rows = self.conn.execute(
                    "SELECT * FROM messages WHERE board = ? AND channel = ? AND ts < ? ORDER BY id ASC",
                    (self.board_name, ch_filter, cutoff),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM messages WHERE board = ? AND ts < ? ORDER BY id ASC",
                    (self.board_name, cutoff),
                ).fetchall()
            to_delete.extend(dict(r) for r in rows)
        elif keep > 0:
            if ch_filter:
                rows = self.conn.execute(
                    """
                    SELECT * FROM messages WHERE board = ? AND channel = ? AND id NOT IN (
                        SELECT id FROM messages WHERE board = ? AND channel = ? ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                    """,
                    (self.board_name, ch_filter, self.board_name, ch_filter, keep),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT * FROM messages WHERE board = ? AND id NOT IN (
                        SELECT id FROM messages WHERE board = ? ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                    """,
                    (self.board_name, self.board_name, keep),
                ).fetchall()
            to_delete.extend(dict(r) for r in rows)

        if not to_delete:
            return 0
        if archive_path:
            os.makedirs(os.path.dirname(os.path.abspath(archive_path)), exist_ok=True)
            with open(archive_path, "a", encoding="utf-8") as af:
                for row in to_delete:
                    af.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")
        ids = [r["id"] for r in to_delete]
        placeholders = ",".join("?" for _ in ids)
        self.conn.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", ids)
        self.conn.execute("DELETE FROM deliveries WHERE message_id NOT IN (SELECT id FROM messages)")
        self.conn.commit()
        self.sync_state_snapshot()
        return len(ids)

    def delete_message(self, msg_id: int) -> bool:
        self.conn.execute("DELETE FROM deliveries WHERE message_id = ?", (msg_id,))
        cur = self.conn.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
        self.conn.commit()
        if cur.rowcount > 0:
            self._scrub_events_for_message(msg_id)
            self._append_event({"type": "message_delete", "ts": time.time(), "board": self.board_name, "id": msg_id})
            self.sync_state_snapshot()
            return True
        return False

    # --- Deliveries ---
    def create_delivery(
        self,
        message_id: int,
        target_name: str,
        status: str = "queued",
        attempts: int = 0,
        last_error: Optional[str] = None,
    ) -> dict[str, Any]:
        now = time.time()
        cur = self.conn.execute(
            """
            INSERT INTO deliveries (message_id, target_name, status, attempts, created_at, updated_at, last_error)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (message_id, target_name, status, attempts, now, now, last_error),
        )
        self.conn.commit()
        d_id = cur.lastrowid
        assert d_id is not None
        row = self.conn.execute("SELECT * FROM deliveries WHERE id = ?", (d_id,)).fetchone()
        assert row is not None
        rec = dict(row)
        self._append_event({"type": "delivery_create", "ts": now, "board": self.board_name, "delivery": rec})
        self.sync_state_snapshot()
        return rec

    def update_delivery(
        self,
        delivery_id: int,
        status: str,
        inc_attempt: bool = False,
        last_error: Optional[str] = None,
    ) -> None:
        now = time.time()
        if inc_attempt:
            self.conn.execute(
                "UPDATE deliveries SET status = ?, attempts = attempts + 1, updated_at = ?, last_error = ? WHERE id = ?",
                (status, now, last_error, delivery_id),
            )
        else:
            self.conn.execute(
                "UPDATE deliveries SET status = ?, updated_at = ?, last_error = ? WHERE id = ?",
                (status, now, last_error, delivery_id),
            )
        self.conn.commit()
        self._append_event(
            {"type": "delivery_update", "ts": now, "board": self.board_name, "id": delivery_id, "status": status, "error": last_error}
        )
        self.sync_state_snapshot()

    def delete_delivery(self, delivery_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))
        self.conn.commit()
        if cur.rowcount > 0:
            self.sync_state_snapshot()
            return True
        return False

    def list_deliveries(self, include_all: bool = False, limit: int = 200) -> list[dict[str, Any]]:
        if include_all:
            rows = self.conn.execute(
                """
                SELECT d.*, m.sender, m.body, m.ts AS msg_ts, m.board
                FROM deliveries d
                LEFT JOIN messages m ON m.id = d.message_id
                ORDER BY d.id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT d.*, m.sender, m.body, m.ts AS msg_ts, m.board
                FROM deliveries d
                LEFT JOIN messages m ON m.id = d.message_id
                WHERE d.status IN ('queued', 'blocked', 'deferred_typing', 'failed')
                ORDER BY d.id ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


def _prepare_notification_title(title: str) -> Optional[str]:
    """Return prefixed notification title, or None when BOARD_NO_NOTIFY=1 suppresses notifications."""
    if os.environ.get("BOARD_NO_NOTIFY", "").strip().lower() in ("1", "true", "yes"):
        return None
    prefix = os.environ.get("BOARD_NOTIFY_PREFIX", "")
    return f"{prefix}{title}" if prefix else title


class PaneDriver:
    """Abstract pane/multiplexer driver interface for agent discovery and dispatch."""

    name: str = "standalone"

    @property
    def enabled(self) -> bool:
        return False

    def current_pane_id(self) -> Optional[str]:
        return None

    def agent_list(self, machine: Optional[str] = None) -> list[dict[str, Any]]:
        return []

    def pane_get(self, pane_id: str, machine: Optional[str] = None) -> Optional[dict[str, Any]]:
        return None

    def pane_list(self, workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
        return []

    def agent_prompt(self, target: str, text: str, machine: Optional[str] = None) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support agent_prompt"

    def agent_rename(self, target: str, name: str) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support agent_rename"

    def agent_focus(self, target: str) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support agent_focus"

    def agent_read(self, target: str, lines: int = 30) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support agent_read"

    def pane_read_visible(self, target: str, lines: int = 12, machine: Optional[str] = None) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support pane_read_visible"

    def pane_split(self, direction: str, ratio: float, cwd: str, focus: bool) -> tuple[bool, str, str]:
        return False, "", f"{self.name} driver does not support pane_split"

    def pane_run(self, pane_id: str, command: str) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support pane_run"

    def agent_start(self, name: str, kind: str, pane_id: str) -> tuple[bool, str]:
        return False, f"{self.name} driver does not support agent_start"

    def notify(self, title: str, body: str) -> None:
        return None


class StandaloneDriver(PaneDriver):
    """Queue/DB-only driver when no terminal multiplexer is active."""

    name = "standalone"


class HerdrDriver(PaneDriver):
    """Thin wrapper around the `herdr` CLI. Degrades cleanly when HERDR_ENV != 1."""

    name = "herdr"

    def __init__(self, machine: Optional[str] = None, force_enable: bool = False) -> None:
        self.machine = machine
        self._force_enable = force_enable
        hb = os.environ.get("HERDR_BIN")
        if not hb:
            hb = shutil.which("herdr")
            if not hb:
                for cand in (
                    os.path.expanduser("~/.local/bin/herdr"),
                    "/usr/local/bin/herdr",
                    "/usr/bin/herdr",
                ):
                    if os.path.exists(cand):
                        hb = cand
                        break
        self.herdr_bin = hb or "herdr"

    @property
    def enabled(self) -> bool:
        return self._force_enable or os.environ.get("HERDR_ENV") == "1"

    _MACHINE_CIRCUIT_UNTIL: dict[str, float] = {}
    CIRCUIT_COOLDOWN_S: float = 45.0
    REMOTE_TIMEOUT_S: float = 2.0

    @classmethod
    def reset_circuit(cls, machine: Optional[str] = None) -> None:
        if machine is None:
            cls._MACHINE_CIRCUIT_UNTIL.clear()
        else:
            cls._MACHINE_CIRCUIT_UNTIL.pop(machine, None)

    @classmethod
    def is_circuit_open(cls, machine: str) -> bool:
        until = cls._MACHINE_CIRCUIT_UNTIL.get(machine)
        if until is None:
            return False
        if time.monotonic() < until:
            return True
        cls._MACHINE_CIRCUIT_UNTIL.pop(machine, None)
        return False

    @classmethod
    def _trip_circuit(cls, machine: str) -> None:
        cls._MACHINE_CIRCUIT_UNTIL[machine] = time.monotonic() + cls.CIRCUIT_COOLDOWN_S

    def current_pane_id(self) -> Optional[str]:
        return os.environ.get("HERDR_PANE_ID")

    _CONNECTIVITY_ERROR_MARKERS: tuple[str, ...] = (
        "timed out",
        "connectionaborted",
        "connection refused",
        "permission denied",
        "unreachable",
        "could not resolve hostname",
        "no route to host",
        "broken pipe",
        "ssh",
        "unknown machine",
        "connection reset",
        "network is down",
    )

    @classmethod
    def _is_connectivity_error(cls, stdout: str, stderr: str) -> bool:
        combined = f"{stderr}\n{stdout}".lower()
        return any(marker in combined for marker in cls._CONNECTIVITY_ERROR_MARKERS)

    def _run(self, args: list[str], timeout: float = 5.0, machine: Optional[str] = None) -> tuple[int, str, str]:
        if not self.enabled:
            return 1, "", "HERDR_ENV != 1"
        cmd = [self.herdr_bin]
        eff_machine = machine or self.machine
        eff_timeout = timeout
        if eff_machine:
            if self.is_circuit_open(eff_machine):
                return 1, "", f"circuit open for offline machine '{eff_machine}'"
            cmd.extend(["--machine", eff_machine])
            eff_timeout = min(timeout, self.REMOTE_TIMEOUT_S)
        cmd.extend(args)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=eff_timeout)
            if eff_machine:
                if proc.returncode == 0 or not self._is_connectivity_error(proc.stdout, proc.stderr):
                    self._MACHINE_CIRCUIT_UNTIL.pop(eff_machine, None)
                else:
                    self._trip_circuit(eff_machine)
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        except Exception as exc:
            if eff_machine:
                self._trip_circuit(eff_machine)
            return 1, "", str(exc)

    def _run_json(self, args: list[str], timeout: float = 5.0, machine: Optional[str] = None) -> tuple[bool, dict[str, Any], str]:
        rc, out, err = self._run(args, timeout=timeout, machine=machine)
        if rc != 0:
            return False, {}, err or out or f"herdr exit {rc}"
        try:
            data = json.loads(out) if out else {}
            return True, data, ""
        except json.JSONDecodeError:
            return False, {}, out or err

    def agent_list(self, machine: Optional[str] = None) -> list[dict[str, Any]]:
        ok, data, _ = self._run_json(["agent", "list"], machine=machine)
        if not ok:
            return []
        return list(data.get("result", {}).get("agents", []))

    def pane_get(self, pane_id: str, machine: Optional[str] = None) -> Optional[dict[str, Any]]:
        ok, data, _ = self._run_json(["pane", "get", pane_id], machine=machine)
        if not ok:
            return None
        pane = data.get("result", {}).get("pane")
        return pane if isinstance(pane, dict) else None

    def pane_list(self, workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
        args = ["pane", "list"]
        if workspace_id:
            args.extend(["--workspace", workspace_id])
        ok, data, _ = self._run_json(args)
        if not ok:
            return []
        return list(data.get("result", {}).get("panes", []))

    def agent_prompt(self, target: str, text: str, machine: Optional[str] = None) -> tuple[bool, str]:
        rc, out, err = self._run(["agent", "prompt", target, text], timeout=10.0, machine=machine)
        if rc == 0:
            return True, ""
        return False, err or out or f"herdr agent prompt failed (rc={rc})"

    def agent_rename(self, target: str, name: str) -> tuple[bool, str]:
        rc, out, err = self._run(["agent", "rename", target, name], timeout=5.0)
        return rc == 0, err or out

    def agent_focus(self, target: str) -> tuple[bool, str]:
        rc, out, err = self._run(["agent", "focus", target], timeout=5.0)
        return rc == 0, err or out

    def agent_read(self, target: str, lines: int = 30) -> tuple[bool, str]:
        rc, out, err = self._run(["agent", "read", target, "--source", "recent-unwrapped", "--lines", str(lines)], timeout=5.0)
        if rc == 0:
            return True, out
        return False, err or out

    def pane_read_visible(self, target: str, lines: int = 12, machine: Optional[str] = None) -> tuple[bool, str]:
        rc, out, err = self._run(
            ["pane", "read", target, "--source", "visible", "--lines", str(lines)],
            timeout=3.0,
            machine=machine,
        )
        if rc != 0:
            return False, err or out
        # Herdr CLI may exit 0 with a JSON error object (e.g. pane_not_found)
        if out.startswith('{"error":'):
            return False, out
        return True, out

    def pane_split(self, direction: str, ratio: float, cwd: str, focus: bool) -> tuple[bool, str, str]:
        args = ["pane", "split", "--current", "--direction", direction, "--ratio", f"{ratio:.2f}", "--cwd", cwd]
        args.append("--focus" if focus else "--no-focus")
        ok, data, err = self._run_json(args, timeout=5.0)
        if not ok:
            return False, "", err
        pane_id = data.get("result", {}).get("pane", {}).get("pane_id", "")
        return bool(pane_id), pane_id, err

    def pane_run(self, pane_id: str, command: str) -> tuple[bool, str]:
        rc, out, err = self._run(["pane", "run", pane_id, command], timeout=5.0)
        return rc == 0, err or out

    def agent_start(self, name: str, kind: str, pane_id: str) -> tuple[bool, str]:
        rc, out, err = self._run(["agent", "start", name, "--kind", kind, "--pane", pane_id], timeout=35.0)
        return rc == 0, err or out

    def notify(self, title: str, body: str) -> None:
        eff_title = _prepare_notification_title(title)
        if eff_title is None:
            return
        self._run(["notification", "show", eff_title, "--body", body, "--sound", "request"], timeout=3.0)


HerdrClient = HerdrDriver


class TmuxDriver(PaneDriver):
    """Thin wrapper around the `tmux` CLI for standard terminal multiplexer setups."""

    name = "tmux"

    def __init__(self, force_enable: bool = False) -> None:
        self._force_enable = force_enable
        self.tmux_bin = os.environ.get("TMUX_BIN") or shutil.which("tmux") or "tmux"

    @property
    def enabled(self) -> bool:
        return self._force_enable or bool(os.environ.get("TMUX"))

    def current_pane_id(self) -> Optional[str]:
        return os.environ.get("TMUX_PANE")

    def _run(self, args: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
        if not self.enabled:
            return 1, "", "TMUX not set"
        try:
            proc = subprocess.run([self.tmux_bin, *args], capture_output=True, text=True, timeout=timeout)
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        except Exception as exc:
            return 1, "", str(exc)

    def _parse_pane_line(self, line: str) -> Optional[dict[str, Any]]:
        parts = line.split("\t")
        if len(parts) < 4:
            return None
        pane_id, title, cmd, cwd = parts[0], parts[1], parts[2], parts[3]
        raw_name = title if title and title != pane_id else pane_id
        return {
            "pane_id": pane_id,
            "name": sanitize_handle(raw_name) if raw_name != pane_id else pane_id,
            "agent": cmd or "shell",
            "cwd": cwd,
            "agent_status": "idle",
        }

    def agent_list(self, machine: Optional[str] = None) -> list[dict[str, Any]]:
        if machine:
            return []
        rc, out, _ = self._run(["list-panes", "-a", "-F", "#{pane_id}\t#{pane_title}\t#{pane_current_command}\t#{pane_current_path}"])
        if rc != 0 or not out:
            return []
        panes: list[dict[str, Any]] = []
        for line in out.splitlines():
            p = self._parse_pane_line(line)
            if p:
                panes.append(p)
        return panes

    def pane_get(self, pane_id: str, machine: Optional[str] = None) -> Optional[dict[str, Any]]:
        if machine:
            return None
        rc, out, _ = self._run(["display-message", "-p", "-t", pane_id, "-F", "#{pane_id}\t#{pane_title}\t#{pane_current_command}\t#{pane_current_path}"])
        if rc != 0 or not out:
            return None
        return self._parse_pane_line(out.splitlines()[0])

    def pane_list(self, workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
        return self.agent_list()

    def _resolve_target(self, target: str) -> str:
        if not target or target.startswith("%"):
            return target
        for p in self.agent_list():
            if p.get("name") == target or p.get("pane_id") == target:
                return str(p.get("pane_id") or target)
        return target

    def agent_prompt(self, target: str, text: str, machine: Optional[str] = None) -> tuple[bool, str]:
        if machine:
            return False, "tmux driver does not support remote --machine"
        resolved = self._resolve_target(target)
        payload = " | ".join(ln.strip() for ln in text.splitlines() if ln.strip()) if "\n" in text else text
        rc1, out1, err1 = self._run(["send-keys", "-t", resolved, "-l", payload], timeout=10.0)
        if rc1 != 0:
            return False, err1 or out1 or f"tmux send-keys failed (rc={rc1})"
        rc2, out2, err2 = self._run(["send-keys", "-t", resolved, "Enter"], timeout=5.0)
        if rc2 == 0:
            return True, ""
        return False, err2 or out2 or f"tmux Enter failed (rc={rc2})"

    def agent_rename(self, target: str, name: str) -> tuple[bool, str]:
        rc, out, err = self._run(["select-pane", "-t", self._resolve_target(target), "-T", name], timeout=5.0)
        return rc == 0, err or out

    def agent_focus(self, target: str) -> tuple[bool, str]:
        rc, out, err = self._run(["select-pane", "-t", self._resolve_target(target)], timeout=5.0)
        return rc == 0, err or out

    def agent_read(self, target: str, lines: int = 30) -> tuple[bool, str]:
        rc, out, err = self._run(["capture-pane", "-p", "-t", self._resolve_target(target), "-S", f"-{lines}"], timeout=5.0)
        if rc == 0:
            return True, out
        return False, err or out

    def pane_read_visible(self, target: str, lines: int = 12, machine: Optional[str] = None) -> tuple[bool, str]:
        if machine:
            return False, "tmux driver does not support remote --machine"
        rc, out, err = self._run(["capture-pane", "-p", "-t", self._resolve_target(target), "-S", f"-{lines}"], timeout=3.0)
        if rc == 0:
            return True, out
        return False, err or out

    def pane_split(self, direction: str, ratio: float, cwd: str, focus: bool) -> tuple[bool, str, str]:
        pct = max(5, min(95, int(round(ratio * 100))))
        flag = "-h" if direction == "right" else "-v"
        args = ["split-window", flag, "-p", str(pct), "-c", cwd, "-P", "-F", "#{pane_id}"]
        if not focus:
            args.insert(1, "-d")
        rc, out, err = self._run(args, timeout=5.0)
        if rc != 0 or not out:
            return False, "", err or out or "tmux split-window failed"
        return True, out.splitlines()[0].strip(), ""

    def pane_run(self, pane_id: str, command: str) -> tuple[bool, str]:
        return self.agent_prompt(pane_id, command)

    def agent_start(self, name: str, kind: str, pane_id: str) -> tuple[bool, str]:
        self.agent_rename(pane_id, name)
        return self.pane_run(pane_id, kind)

    def notify(self, title: str, body: str) -> None:
        eff_title = _prepare_notification_title(title)
        if eff_title is None:
            return
        self._run(["display-message", f"{eff_title}: {body}"], timeout=3.0)


def create_pane_driver(driver: Optional[str] = None, machine: Optional[str] = None) -> PaneDriver:
    """Resolve pane driver from CLI flag, BOARD_PANE_DRIVER env, or active environment."""
    choice = (driver or os.environ.get("BOARD_PANE_DRIVER") or "auto").strip().lower()
    if choice == "auto":
        if os.environ.get("HERDR_ENV") == "1":
            choice = "herdr"
        elif os.environ.get("TMUX"):
            choice = "tmux"
        else:
            choice = "standalone"
    if choice == "herdr":
        return HerdrDriver(machine=machine, force_enable=(driver == "herdr" or os.environ.get("BOARD_PANE_DRIVER") == "herdr"))
    if choice == "tmux":
        return TmuxDriver(force_enable=(driver == "tmux" or os.environ.get("BOARD_PANE_DRIVER") == "tmux"))
    return StandaloneDriver()


def build_envelope(msg: dict[str, Any], target_name: str) -> str:
    ts_str = fmt_ts(float(msg["ts"]))
    head = f"[board #{msg['id']} {ts_str} from @{msg['sender']}] {msg['body']}"
    hint = f"(reply via: board post \"...\" --as {target_name} --reply {msg['id']})"
    return f"{head}\n{hint}"


def build_batch_envelope(msgs: list[dict[str, Any]], target_name: str) -> str:
    if len(msgs) == 1:
        return build_envelope(msgs[0], target_name)
    lines = [f"[board batched {len(msgs)} msgs for @{target_name}]"]
    for m in msgs:
        lines.append(f"- #{m['id']} {fmt_ts(float(m['ts']))} @{m['sender']}: {m['body']}")
    last_id = msgs[-1]["id"]
    lines.append(f"(reply via: board post \"...\" --as {target_name} --reply {last_id})")
    return "\n".join(lines)


_HORIZ_RULE_RE = re.compile(r"^[╭╮╰╯┌┐└┘├┤┬┴┼─━═┄┅┈┉\-_]{8,}$")
_PROMPT_PREFIX_RE = re.compile(r"^[>›❯»](.*)$")


def _strip_box_line(line: str) -> str:
    s = line.strip()
    if len(s) >= 2 and s[0] in ("│", "┃") and s[-1] in ("│", "┃"):
        s = s[1:-1].strip()
    elif s and s[0] in ("│", "┃"):
        s = s[1:].strip()
    return s


def pane_has_unsent_input(visible_text: str) -> bool:
    """Detect unsent user text in an idle agent pane's visible prompt input box.

    Inspects the prompt box bounded by horizontal rule lines (e.g. '────') or a
    trailing prompt line ('>' / '›' / '❯'). Treats empty '>'/'›' as clear and
    degrades gracefully (returns False) on unrecognized or empty terminal output.
    """
    if not visible_text or not visible_text.strip():
        return False
    cleaned = strip_ansi(visible_text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = cleaned.split("\n")

    rule_indices = [idx for idx, ln in enumerate(lines) if _HORIZ_RULE_RE.match(ln.strip())]

    # Case 1: Prompt box bounded by two horizontal rule lines.
    for i in range(len(rule_indices) - 1, 0, -1):
        bot_idx = rule_indices[i]
        top_idx = rule_indices[i - 1]
        if bot_idx - top_idx <= 1 or bot_idx - top_idx > 12:
            continue
        inner = [_strip_box_line(ln) for ln in lines[top_idx + 1 : bot_idx]]
        non_empty = [ln for ln in inner if ln]
        if not non_empty:
            continue
        prompt_line_idx: Optional[int] = None
        for j, ln in enumerate(non_empty):
            if _PROMPT_PREFIX_RE.match(ln):
                prompt_line_idx = j
                break
        if prompt_line_idx is not None:
            m = _PROMPT_PREFIX_RE.match(non_empty[prompt_line_idx])
            assert m is not None
            after_glyph = m.group(1).strip()
            if after_glyph or len(non_empty) > 1:
                return True
            return False

    # Case 2: Single top horizontal rule near the bottom, or bare trailing prompt line.
    if rule_indices and (len(lines) - 1 - rule_indices[-1]) <= 6:
        tail = [_strip_box_line(ln) for ln in lines[rule_indices[-1] + 1 :] if _strip_box_line(ln)]
    else:
        tail = [_strip_box_line(ln) for ln in lines if _strip_box_line(ln)][-2:]
    for ln in reversed(tail):
        if _HORIZ_RULE_RE.match(ln):
            continue
        m = _PROMPT_PREFIX_RE.match(ln)
        if m:
            return bool(m.group(1).strip())
    return False


def adaptive_flush_interval(wait_elapsed_s: float) -> float:
    """Return adaptive _flush poll interval: 1s (<60s), 3s (60-300s), 5s (>=300s)."""
    if wait_elapsed_s < 60.0:
        return 1.0
    if wait_elapsed_s < 300.0:
        return 3.0
    return 5.0


class Dispatcher:
    """Routes @mentions to idle/working/blocked Herdr agents and manages queued batch flushes."""

    TYPING_ALERT_GRACE_S: float = 15.0
    REMOTE_OFFLINE_FAIL_S: float = 300.0

    def __init__(self, store: BoardStore, herdr: HerdrClient, local: bool, db_path: Optional[str]) -> None:
        self.store = store
        self.herdr = herdr
        self.local = local
        self.db_path = db_path
        self._standby_mem: dict[str, dict[str, Any]] = {}

    def _standby_file(self) -> Optional[Path]:
        sd = getattr(self.store, "state_dir", None)
        return (Path(sd) / "standby_alerts.json") if sd is not None else None

    def _load_standby_state(self) -> dict[str, dict[str, Any]]:
        sf = self._standby_file()
        if sf is None:
            return dict(self._standby_mem)
        if not sf.is_file():
            return {}
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_standby_state(self, state: dict[str, dict[str, Any]]) -> None:
        self._standby_mem = dict(state)
        sf = self._standby_file()
        if sf is None:
            return
        try:
            sf.parent.mkdir(parents=True, exist_ok=True)
            tmp = sf.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, sf)
        except OSError:
            pass

    def _record_typing_standby(self, target_name: str, waiting_count: int, now: Optional[float] = None) -> bool:
        """Track standby duration and fire ONE debounced alert after TYPING_ALERT_GRACE_S."""
        ts = time.time() if now is None else now
        state = self._load_standby_state()
        key = f"{self.store.board_name}:{target_name}"
        entry = state.get(key)
        fired = False
        if not isinstance(entry, dict) or "first_seen" not in entry:
            state[key] = {"first_seen": ts, "notified": False}
        else:
            if not entry.get("notified") and (ts - float(entry["first_seen"])) >= self.TYPING_ALERT_GRACE_S:
                title = f"board: @{target_name} has unsent input — {waiting_count} msg(s) waiting"
                body = f"Clear or send the draft in @{target_name}'s pane to auto-deliver queued message(s)."
                self.herdr.notify(title, body)
                entry["notified"] = True
                fired = True
        self._save_standby_state(state)
        return fired

    def _clear_typing_standby(self, target_name: str) -> None:
        state = self._load_standby_state()
        key = f"{self.store.board_name}:{target_name}"
        off_key = f"offline:{self.store.board_name}:{target_name}"
        changed = False
        if key in state:
            state.pop(key, None)
            changed = True
        if off_key in state:
            state.pop(off_key, None)
            changed = True
        if changed:
            self._save_standby_state(state)

    def _record_remote_offline(self, target_name: str, now: Optional[float] = None) -> float:
        """Record first_seen timestamp for an offline remote target and return elapsed seconds."""
        ts = time.time() if now is None else now
        state = self._load_standby_state()
        off_key = f"offline:{self.store.board_name}:{target_name}"
        entry = state.get(off_key)
        if not isinstance(entry, dict) or "first_seen" not in entry:
            state[off_key] = {"first_seen": ts}
            self._save_standby_state(state)
            return 0.0
        return max(0.0, ts - float(entry["first_seen"]))

    def _notify_sender_delivery_failed(
        self,
        msg: Optional[dict[str, Any]],
        target_name: str,
        reason: str,
        agents: Optional[list[dict[str, Any]]] = None,
    ) -> Optional[dict[str, Any]]:
        """Emit ONE loop-safe continuation notice back to the original sender on terminal failure."""
        if not msg:
            return None
        msg_kind = str(msg.get("kind") or "").lower()
        orig_sender = str(msg.get("sender") or "").lstrip("@").strip()
        orig_body = str(msg.get("body") or "")
        # Strict loop guard: never recurse on failure notices or board/system messages
        if (
            msg_kind == "delivery_failed"
            or orig_sender.lower() in ("", "board", "system")
            or orig_body.startswith("[board] delivery failed:")
        ):
            return None

        notice_body = f"[board] delivery failed: #{msg['id']} could not reach @{target_name} ({reason})"
        notice_msg = self.store.post_message(
            sender="board",
            body=notice_body,
            kind="delivery_failed",
            reply_to=msg["id"],
            mentions=[],
            channel=msg.get("channel") or "general",
            severity="alert",
        )

        # If original sender is human, log + desktop/herdr notify without pane injection
        if orig_sender.lower() in get_human_handles():
            self.herdr.notify(f"board: delivery failed -> @{target_name}", notice_body)
            return notice_msg

        # If original sender is a registered non-human agent (and not the failed target itself), notify once
        m_sender = self.store.get_member(orig_sender)
        if m_sender is None or orig_sender.lower() == target_name.lower() or not self.herdr.enabled:
            return notice_msg

        eff_agents = agents if agents is not None else self.herdr.agent_list()
        s_name, s_target, s_status = self._resolve_target(orig_sender, eff_agents)
        if not s_target:
            return notice_msg
        s_machine = (m_sender.get("machine") or None) if m_sender else None
        if s_status in ("idle", "done"):
            s_pane = self._resolve_pane_id(orig_sender, eff_agents, m_sender)
            if not self._pane_has_unsent_input(s_pane, s_target, machine=s_machine):
                env = build_envelope(notice_msg, s_name)
                ok, err = self.herdr.agent_prompt(s_target, env, machine=s_machine)
                self.store.create_delivery(
                    notice_msg["id"],
                    s_name,
                    status="sent" if ok else "failed",
                    attempts=1,
                    last_error=None if ok else err,
                )
                return notice_msg
        self.store.create_delivery(notice_msg["id"], s_name, status="queued", attempts=0)
        return notice_msg

    def _resolve_pane_id(
        self,
        token: str,
        agents: list[dict[str, Any]],
        m_rec: Optional[dict[str, Any]],
    ) -> Optional[str]:
        eff_agents = self.herdr.agent_list(machine=m_rec["machine"]) if (m_rec and m_rec.get("machine")) else agents
        if m_rec:
            a = self._lookup_live_agent(m_rec.get("pane_id"), m_rec.get("herdr_name"), m_rec["name"], eff_agents)
            if a and a.get("pane_id"):
                return str(a["pane_id"])
            if m_rec.get("pane_id"):
                return str(m_rec["pane_id"])
        a = self._lookup_live_agent(token if ":" in token else None, token, token, eff_agents)
        if a and a.get("pane_id"):
            return str(a["pane_id"])
        return None

    def _pane_has_unsent_input(
        self,
        pane_id: Optional[str],
        herdr_target: Optional[str],
        machine: Optional[str] = None,
    ) -> bool:
        if not hasattr(self.herdr, "pane_read_visible"):
            return False
        target = pane_id or herdr_target
        if not target:
            return False
        try:
            ok, text = self.herdr.pane_read_visible(target, lines=12, machine=machine)
        except Exception:
            return False
        if not ok or not text:
            return False
        return pane_has_unsent_input(text)

    def _lookup_live_agent(
        self,
        pane_id: Optional[str],
        herdr_name: Optional[str],
        name: str,
        agents: list[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        by_pane = {a.get("pane_id"): a for a in agents if a.get("pane_id")}
        by_name = {a.get("name"): a for a in agents if a.get("name")}
        a = (by_pane.get(pane_id) if pane_id else None) or (by_name.get(herdr_name) if herdr_name else None) or by_name.get(name)
        if a:
            return a
        if pane_id and self.herdr.enabled:
            pane = self.herdr.pane_get(pane_id)
            if pane and (pane.get("agent") or pane.get("agent_status")):
                return {
                    "pane_id": pane.get("pane_id") or pane_id,
                    "name": pane.get("name"),
                    "agent": pane.get("agent"),
                    "agent_status": pane.get("agent_status") or "unknown",
                    "cwd": pane.get("cwd") or pane.get("foreground_cwd"),
                    "agent_session": pane.get("agent_session") or {},
                }
        return None

    def sync_members_with_herdr(self) -> list[dict[str, Any]]:
        agents_by_machine: dict[str, list[dict[str, Any]]] = {"": self.herdr.agent_list()}
        members = self.store.list_members()
        for m in members:
            mach = m.get("machine") or ""
            if mach and mach not in agents_by_machine:
                agents_by_machine[mach] = self.herdr.agent_list(machine=mach)
            a = self._lookup_live_agent(m.get("pane_id"), m.get("herdr_name"), m["name"], agents_by_machine[mach])
            if a:
                sess = a.get("agent_session") or {}
                self.store.update_member_status(
                    m["name"],
                    status=a.get("agent_status", "unknown"),
                    agent_kind=a.get("agent"),
                    herdr_name=a.get("name"),
                    cwd=a.get("cwd"),
                    session_id=sess.get("value"),
                )
            elif self.herdr.enabled:
                self.store.update_member_status(m["name"], status="offline")
        return self.store.list_members()

    def _resolve_target(
        self, token: str, agents: list[dict[str, Any]]
    ) -> tuple[str, Optional[str], str]:
        """Return (target_name, herdr_target, status)."""
        m = self.store.get_member(token)
        if m:
            eff_agents = self.herdr.agent_list(machine=m["machine"]) if m.get("machine") else agents
            a = self._lookup_live_agent(m.get("pane_id"), m.get("herdr_name"), m["name"], eff_agents)
            if a:
                herdr_target = a.get("name") or a.get("pane_id") or m.get("pane_id")
                return m["name"], herdr_target, a.get("agent_status", "unknown")
            herdr_target = m.get("herdr_name") or m.get("pane_id")
            return m["name"], herdr_target, m.get("status", "offline")

        # Fallback: direct live herdr agent name or pane_id
        a = self._lookup_live_agent(token if ":" in token else None, token, token, agents)
        if a:
            herdr_target = a.get("name") or a.get("pane_id")
            return token, herdr_target, a.get("agent_status", "unknown")
        return token, None, "offline"

    def spawn_background_flush(self) -> None:
        if not self.herdr.enabled:
            return
        cmd = [sys.executable, os.path.abspath(__file__)]
        if self.db_path:
            cmd.extend(["--db", self.db_path])
        elif self.local:
            cmd.append("--local")
        cmd.extend(["--board", self.store.board_name, "_flush"])
        try:
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            pass

    def dispatch_message(self, msg: dict[str, Any], force: bool = False) -> list[dict[str, Any]]:
        mentions = json.loads(msg.get("mentions_json") or "[]")
        ch = msg.get("channel") or "general"
        subs = self.store.list_channel_subs(ch) if ch != "general" else []
        sender_norm = str(msg.get("sender") or "").lstrip("@").strip().lower()
        reply_target: Optional[str] = None
        reply_to = msg.get("reply_to")
        if reply_to is not None:
            try:
                parent = self.store.get_message(int(reply_to))
            except (TypeError, ValueError):
                parent = None
            if parent and parent.get("sender"):
                cand = str(parent["sender"]).lstrip("@").strip()
                if cand and cand.lower() != sender_norm:
                    reply_target = cand
        if not mentions and not subs and not reply_target:
            return []

        agents = self.herdr.agent_list() if self.herdr.enabled else []
        targets: list[str] = []
        seen: set[str] = set()
        sub_set = set(subs)
        for tok in mentions:
            if tok == "all":
                for m in self.store.list_members():
                    m_key = m["name"].lower()
                    if m_key != sender_norm and m_key not in seen:
                        seen.add(m_key)
                        targets.append(m["name"])
            else:
                t_key = tok.lower()
                if t_key != sender_norm and t_key not in seen:
                    seen.add(t_key)
                    targets.append(tok)
        if reply_target and reply_target.lower() not in seen:
            seen.add(reply_target.lower())
            targets.append(reply_target)
        for sub in subs:
            s_key = sub.lower()
            if s_key != sender_norm and s_key not in seen:
                seen.add(s_key)
                targets.append(sub)

        results: list[dict[str, Any]] = []
        need_flush = False
        human_handles = get_human_handles()
        for tok in targets:
            if tok.lower() in human_handles:
                rec = self.store.create_delivery(msg["id"], tok, status="attention", attempts=1)
                results.append(rec)
                notify_desktop(f"board: @{msg['sender']} -> @{tok}", msg["body"])
                continue
            if not self.herdr.enabled:
                continue
            t_name, herdr_target, status = self._resolve_target(tok, agents)
            m_rec = self.store.get_member(t_name)
            t_machine = (m_rec.get("machine") or None) if m_rec else None
            if not herdr_target:
                # Ignore unknown @tokens (e.g. @param / @decorator in code) unless explicitly registered/subscribed
                if m_rec is None and tok not in sub_set:
                    continue
                rec = self.store.create_delivery(
                    msg["id"], t_name, status="failed", attempts=0, last_error="target not found in members or live agents"
                )
                self._notify_sender_delivery_failed(msg, t_name, "target not found in members or live agents", agents=agents)
                results.append(rec)
                continue

            if status == "blocked" and not force:
                rec = self.store.create_delivery(
                    msg["id"], t_name, status="blocked", attempts=0, last_error="target agent is blocked"
                )
                self.herdr.notify(
                    f"Board: @{t_name} blocked",
                    f"Message #{msg['id']} from @{msg['sender']} is waiting",
                )
                need_flush = True
                results.append(rec)
                continue

            if status in ("idle", "done") or force:
                pane_id = self._resolve_pane_id(tok, agents, m_rec)
                if not force and self._pane_has_unsent_input(pane_id, herdr_target, machine=t_machine):
                    rec = self.store.create_delivery(
                        msg["id"],
                        t_name,
                        status="deferred_typing",
                        attempts=0,
                        last_error="unsent input in pane",
                    )
                    waiting_n = sum(
                        1
                        for d in self.store.list_deliveries(include_all=False)
                        if d["target_name"] == t_name and d["status"] in ("queued", "blocked", "deferred_typing")
                    )
                    self._record_typing_standby(t_name, max(1, waiting_n))
                    need_flush = True
                    results.append(rec)
                    continue
                env = build_envelope(msg, t_name)
                ok, err = self.herdr.agent_prompt(herdr_target, env, machine=t_machine)
                if ok:
                    self._clear_typing_standby(t_name)
                rec = self.store.create_delivery(
                    msg["id"],
                    t_name,
                    status="sent" if ok else "failed",
                    attempts=1,
                    last_error=None if ok else err,
                )
                if not ok:
                    self._notify_sender_delivery_failed(msg, t_name, err or "delivery failed", agents=agents)
                results.append(rec)
                continue

            # working / unknown / offline -> queue and schedule background _flush
            rec = self.store.create_delivery(msg["id"], t_name, status="queued", attempts=0)
            need_flush = True
            results.append(rec)

        if need_flush:
            self.spawn_background_flush()
        return results

    def flush_once(self, now: Optional[float] = None) -> tuple[int, int]:
        """Try to flush queued/blocked/deferred_typing deliveries once. Returns (sent_count, remaining_pending)."""
        pending = [
            d for d in self.store.list_deliveries(include_all=False)
            if d["status"] in ("queued", "blocked", "deferred_typing")
        ]
        if not pending or not self.herdr.enabled:
            return 0, len(pending)

        agents = self.herdr.agent_list()
        by_target: dict[str, list[dict[str, Any]]] = {}
        for d in pending:
            by_target.setdefault(d["target_name"], []).append(d)

        sent = 0
        remaining = 0
        for t_name, d_list in by_target.items():
            _, herdr_target, status = self._resolve_target(t_name, agents)
            m_rec = self.store.get_member(t_name)
            t_machine = (m_rec.get("machine") or None) if m_rec else None
            if not herdr_target:
                for d in d_list:
                    self.store.update_delivery(d["id"], "failed", inc_attempt=False, last_error="target unavailable")
                    self._notify_sender_delivery_failed(
                        self.store.get_message(d["message_id"]), t_name, "target unavailable", agents=agents
                    )
                self._clear_typing_standby(t_name)
                continue

            if t_machine and (status == "offline" or HerdrDriver.is_circuit_open(t_machine)):
                offline_elapsed = self._record_remote_offline(t_name, now=now)
                if offline_elapsed > self.REMOTE_OFFLINE_FAIL_S:
                    reason = f"remote machine '{t_machine}' offline/unreachable (>{int(self.REMOTE_OFFLINE_FAIL_S)}s)"
                    for d in d_list:
                        self.store.update_delivery(d["id"], "failed", inc_attempt=False, last_error=reason)
                        self._notify_sender_delivery_failed(
                            self.store.get_message(d["message_id"]), t_name, reason, agents=agents
                        )
                    self._clear_typing_standby(t_name)
                    continue
                remaining += len(d_list)
                continue

            if status == "blocked":
                newly_blocked = any(d["status"] != "blocked" for d in d_list)
                for d in d_list:
                    if d["status"] != "blocked":
                        self.store.update_delivery(d["id"], "blocked", inc_attempt=False, last_error="target agent is blocked")
                if newly_blocked:
                    self.herdr.notify(
                        f"Board: @{t_name} blocked",
                        f"{len(d_list)} queued message(s) waiting",
                    )
                remaining += len(d_list)
                continue

            if status in ("idle", "done"):
                pane_id = self._resolve_pane_id(t_name, agents, m_rec)
                if self._pane_has_unsent_input(pane_id, herdr_target, machine=t_machine):
                    for d in d_list:
                        if d["status"] != "deferred_typing":
                            self.store.update_delivery(
                                d["id"], "deferred_typing", inc_attempt=False, last_error="unsent input in pane"
                            )
                    self._record_typing_standby(t_name, len(d_list), now=now)
                    remaining += len(d_list)
                    continue

                msgs = [self.store.get_message(d["message_id"]) for d in d_list]
                valid_msgs = [m for m in msgs if m is not None]
                if not valid_msgs:
                    for d in d_list:
                        self.store.update_delivery(d["id"], "cancelled", last_error="message deleted")
                    self._clear_typing_standby(t_name)
                    continue
                env = build_batch_envelope(valid_msgs, t_name)
                ok, err = self.herdr.agent_prompt(herdr_target, env, machine=t_machine)
                if ok:
                    self._clear_typing_standby(t_name)
                for d in d_list:
                    if ok:
                        self.store.update_delivery(d["id"], "sent", inc_attempt=True, last_error=None)
                        sent += 1
                    else:
                        self.store.update_delivery(d["id"], "failed", inc_attempt=True, last_error=err)
                        self._notify_sender_delivery_failed(
                            self.store.get_message(d["message_id"]), t_name, err or "delivery failed", agents=agents
                        )
                continue

            remaining += len(d_list)

        return sent, remaining

    def run_flush_daemon(self, max_wait_s: Optional[float] = None) -> int:
        """Adaptive self-exiting background queue drainer guarded by pump.lock.

        Waits indefinitely while remaining > 0 (unless max_wait_s is set), using
        adaptive sleep intervals (1s -> 3s -> 5s, reset to 1s whenever sent > 0).
        """
        with open(self.store.lock_file, "w", encoding="utf-8") as lock_fp:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0

            start = time.monotonic()
            wait_since = start
            deadline = (start + max_wait_s) if max_wait_s is not None else None
            while deadline is None or time.monotonic() < deadline:
                sent, remaining = self.flush_once()
                if remaining == 0:
                    break
                now_m = time.monotonic()
                if sent > 0:
                    wait_since = now_m
                sleep_s = adaptive_flush_interval(now_m - wait_since)
                if deadline is not None:
                    sleep_s = min(sleep_s, max(0.0, deadline - now_m))
                if sleep_s > 0:
                    time.sleep(sleep_s)
        return 0


# ---------------------------------------------------------------------------
# CLI Helpers & Subcommands
# ---------------------------------------------------------------------------

DEFAULT_HUMAN_HANDLES = ("user", "human")


def get_human_handles() -> set[str]:
    """Return configured human attention handles (BOARD_HUMAN env, default human/user)."""
    raw = os.environ.get("BOARD_HUMAN", "").strip()
    if not raw:
        return set(DEFAULT_HUMAN_HANDLES)
    handles = {h.strip().lstrip("@").lower() for h in raw.split(",") if h.strip()}
    return handles or set(DEFAULT_HUMAN_HANDLES)


def default_human_handle() -> str:
    """Return the first configured human handle (BOARD_HUMAN env, default 'human')."""
    raw = os.environ.get("BOARD_HUMAN", "").strip()
    if raw:
        for h in raw.split(","):
            cleaned = h.strip().lstrip("@").lower()
            if cleaned:
                return cleaned
    return DEFAULT_HUMAN_HANDLES[0]


def is_human_authorized(store: Any, sender: str, tui_secret: Optional[str] = None, expected_secret: Optional[str] = None) -> bool:
    """Authorize posting as a reserved human handle via TUI secret or BOARD_HUMAN_KEY."""
    if sender.strip().lstrip("@").lower() not in get_human_handles():
        return True
    if tui_secret and expected_secret and hmac.compare_digest(tui_secret, expected_secret):
        return True
    env_key = os.environ.get("BOARD_HUMAN_KEY", "").strip()
    if not env_key:
        return False
    state_dir = getattr(store, "state_dir", None)
    if state_dir is not None:
        key_file = Path(state_dir) / "human.key"
        if key_file.is_file():
            try:
                expected_key = key_file.read_text(encoding="utf-8").strip()
                return bool(expected_key) and hmac.compare_digest(env_key, expected_key)
            except OSError:
                return False
    return True


def active_pane_id(driver: Optional[PaneDriver] = None) -> Optional[str]:
    if driver is not None:
        pid = driver.current_pane_id()
        if pid:
            return pid
    return os.environ.get("HERDR_PANE_ID") or os.environ.get("TMUX_PANE")


def parse_duration_seconds(val: str) -> float:
    """Parse duration strings like '60', '60s', '5m', '24h', '7d' into seconds."""
    s = val.strip().lower()
    if s.endswith("d"):
        return float(s[:-1]) * 86400.0
    if s.endswith("h"):
        return float(s[:-1]) * 3600.0
    if s.endswith("m"):
        return float(s[:-1]) * 60.0
    if s.endswith("s"):
        return float(s[:-1])
    return float(s)


def notify_desktop(title: str, body: str) -> None:
    """Best-effort cross-platform notification (notify-send / osascript / terminal bell)."""
    eff_title = _prepare_notification_title(title)
    if eff_title is None:
        return
    ns = shutil.which("notify-send")
    if ns:
        try:
            subprocess.Popen(
                [ns, "-a", "board", eff_title, body[:200]],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception:
            pass
    if sys.platform == "darwin":
        osa = shutil.which("osascript")
        if osa:
            try:
                subprocess.Popen(
                    [
                        osa,
                        "-e",
                        "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                        eff_title[:200],
                        body[:200],
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except Exception:
                pass
    try:
        sys.stderr.write("\a")
        sys.stderr.flush()
    except Exception:
        pass


def resolve_caller_sender(store: BoardStore, explicit_as: Optional[str], driver: Optional[PaneDriver] = None) -> str:
    if explicit_as:
        return explicit_as
    pane_id = active_pane_id(driver)
    if pane_id:
        m = store.find_member_by_pane(pane_id)
        if m:
            return m["name"]
    return os.environ.get("USER", "user")


def format_message_line(m: dict[str, Any]) -> str:
    reply_tag = f" (re #{m['reply_to']})" if m.get("reply_to") else ""
    return f"#{m['id']} [{fmt_ts(float(m['ts']))}] @{m['sender']}{reply_tag}: {m['body']}"


def cmd_register(store: BoardStore, herdr: PaneDriver, args: argparse.Namespace) -> int:
    pane_id = args.pane or active_pane_id(herdr)
    machine = args.machine
    agents = herdr.agent_list() if herdr.enabled else []
    matched = next((a for a in agents if pane_id and a.get("pane_id") == pane_id), None)
    if matched is None and herdr.enabled and pane_id:
        pane = herdr.pane_get(pane_id)
        if pane and (pane.get("agent") or pane.get("agent_status")):
            matched = pane

    raw_name = args.name or (matched.get("name") if matched else None) or Path.cwd().name
    name = sanitize_handle(raw_name)

    agent_kind = matched.get("agent") if matched else None
    herdr_name = matched.get("name") if matched else None
    cwd = (matched.get("cwd") if matched else None) or str(Path.cwd())
    sess = (matched.get("agent_session") or {}).get("value") if matched else None
    status = matched.get("agent_status", "idle") if matched else "idle"

    if herdr.enabled and pane_id and not args.no_rename and VALID_HERDR_NAME_RE.match(name):
        ok, _ = herdr.agent_rename(pane_id, name)
        if ok:
            herdr_name = name

    rec = store.register_member(
        name=name,
        pane_id=pane_id,
        machine=machine,
        agent_kind=agent_kind,
        herdr_name=herdr_name,
        role=args.role,
        cwd=cwd,
        session_id=sess,
        status=status,
    )
    if getattr(args, "json", False):
        print(json.dumps(rec, indent=2, ensure_ascii=False))
    else:
        print(f"registered @{rec['name']} (board={rec['board']}, pane={rec['pane_id'] or '-'}, status={rec['status']})")
    return 0


def cmd_unregister(store: BoardStore, args: argparse.Namespace) -> int:
    name = args.name
    if not name:
        pane_id = active_pane_id()
        if pane_id:
            m = store.find_member_by_pane(pane_id)
            if m:
                name = m["name"]
    if not name:
        print("unregister: provide member name or run inside a registered pane", file=sys.stderr)
        return 1
    if store.unregister_member(name):
        print(f"unregistered @{name}")
        return 0
    print(f"member @{name} not found", file=sys.stderr)
    return 1


def cmd_members(store: BoardStore, dispatcher: Dispatcher, args: argparse.Namespace) -> int:
    members = dispatcher.sync_members_with_herdr() if args.sync else store.list_members()
    typing_counts: dict[str, int] = {}
    for d in store.list_deliveries(include_all=False):
        if d.get("status") == "deferred_typing":
            tgt = d.get("target_name") or ""
            typing_counts[tgt] = typing_counts.get(tgt, 0) + 1
    if args.json:
        out_members: list[dict[str, Any]] = []
        for m in members:
            rec = dict(m)
            t_cnt = typing_counts.get(m["name"], 0)
            if t_cnt > 0:
                rec["standby"] = True
                rec["deferred_typing"] = t_cnt
            out_members.append(rec)
        print(json.dumps(out_members, indent=2, ensure_ascii=False))
        return 0
    if not members:
        print("(no registered members)")
        return 0
    for m in members:
        t_cnt = typing_counts.get(m["name"], 0)
        if t_cnt > 0:
            glyph = STATUS_GLYPHS.get("standby", "✎")
            st_disp = f"standby (unsent input, {t_cnt} queued)"
        else:
            glyph = STATUS_GLYPHS.get(m["status"], "◌")
            st_disp = f"{m['status']:<8}"
        role_s = f" · {m['role']}" if m.get("role") else ""
        pane_s = m.get("pane_id") or "-"
        kind_s = m.get("agent_kind") or "-"
        print(f"{glyph} @{m['name']:<16} {st_disp} pane={pane_s:<8} kind={kind_s}{role_s}")
    return 0


def cmd_post(store: BoardStore, dispatcher: Dispatcher, args: argparse.Namespace) -> int:
    sender = resolve_caller_sender(store, args.sender)
    if args.sender and not is_human_authorized(store, sender):
        print(
            f"board post: @{sender.lstrip('@')} is a reserved human handle (set BOARD_HUMAN_KEY or reply from board ui)",
            file=sys.stderr,
        )
        return 1
    if getattr(args, "stdin", False) or args.message == "-":
        body = sys.stdin.read()
    elif args.message is None:
        print("board post: message body required (or pass '-' / --stdin)", file=sys.stderr)
        return 2
    else:
        body = args.message
    ch = getattr(args, "channel", "general")
    cd_str = getattr(args, "cooldown", None)
    if cd_str:
        cd_secs = parse_duration_seconds(cd_str)
        last_ts = store.latest_channel_ts(ch)
        if last_ts is not None and (time.time() - last_ts) < cd_secs:
            if args.json:
                print(json.dumps({"skipped": True, "reason": "cooldown", "channel": ch}))
            else:
                print(f"skipped (#{store.normalize_channel(ch)} cooldown {cd_str})")
            return 0
    msg = store.post_message(
        sender=sender,
        body=body,
        reply_to=args.reply,
        channel=ch,
        severity=getattr(args, "severity", "info"),
    )
    deliveries: list[dict[str, Any]] = []
    if not args.no_dispatch:
        deliveries = dispatcher.dispatch_message(msg, force=args.force)

    if args.json:
        print(json.dumps({"message": msg, "deliveries": deliveries}, indent=2, ensure_ascii=False))
        return 0

    print(format_message_line(msg))
    for d in deliveries:
        if d["status"] == "deferred_typing":
            print(f"  -> @{d['target_name']}: deferred (unsent input in pane)")
        else:
            err_s = f" ({d['last_error']})" if d.get("last_error") else ""
            print(f"  -> @{d['target_name']}: {d['status']}{err_s}")
    return 0


def resolve_member_for_cursor(store: BoardStore, for_name: Optional[str]) -> Optional[dict[str, Any]]:
    target = for_name.lstrip("@") if for_name else None
    if not target:
        pane_id = active_pane_id()
        if pane_id:
            m = store.find_member_by_pane(pane_id)
            if m:
                target = m["name"]
    return store.get_member(target) if target else None


def cmd_read(store: BoardStore, args: argparse.Namespace) -> int:
    ch = getattr(args, "channel", "general")
    if args.unread:
        if args.for_name:
            member = store.get_member(args.for_name.lstrip("@"))
            if member is None:
                print(f"board read: unknown member @{args.for_name.lstrip('@')}", file=sys.stderr)
                return 1
        else:
            member = resolve_member_for_cursor(store, None)
        since = store.get_last_read(member["name"], ch) if member else 0
        eff_limit = 50 if args.limit is None else args.limit
        msgs = store.read_messages(limit=eff_limit, since_id=since, channel=ch)
        if member and msgs:
            store.advance_last_read(member["name"], max(m["id"] for m in msgs), channel=ch)
    else:
        limit = 10 if args.limit is None else args.limit
        msgs = store.read_messages(limit=limit, since_id=args.since, channel=ch)

    if args.json:
        print(json.dumps(msgs, indent=2, ensure_ascii=False))
        return 0
    for m in msgs:
        print(format_message_line(m))
    return 0


def _match_ask_choice(reply_body: str, choices: list[str]) -> tuple[str, Optional[int]]:
    """Extract normalized choice and 1-based index from a HITL reply body."""
    cleaned = re.sub(r"^(?:@[A-Za-z0-9_-]+\s+)+", "", reply_body.strip()).strip()
    low = cleaned.lower()
    for idx, ch in enumerate(choices, start=1):
        if low == ch.lower():
            return ch, idx
    return cleaned or reply_body.strip(), None


def cmd_ask(store: BoardStore, dispatcher: Dispatcher, args: argparse.Namespace) -> int:
    sender = resolve_caller_sender(store, args.sender)
    if args.sender and not is_human_authorized(store, sender):
        print(
            f"board ask: @{sender.lstrip('@')} is a reserved human handle (set BOARD_HUMAN_KEY or use board ui)",
            file=sys.stderr,
        )
        return 1
    target = args.target.lstrip("@")
    ch = getattr(args, "channel", "general")
    choices_list = [c.strip() for c in (args.choices or "").split(",") if c.strip()]
    choices_s = f" [choices: {' | '.join(choices_list)}]" if choices_list else ""
    body = args.question if f"@{target}" in args.question else f"@{target} {args.question}"
    if choices_s:
        body += choices_s
    msg = store.post_message(
        sender=sender,
        body=body,
        kind="ask",
        channel=ch,
        meta={"choices": choices_list} if choices_list else None,
    )
    dispatcher.dispatch_message(msg)
    print(f"asked #{msg['id']} -> @{target}; waiting for reply...", file=sys.stderr)
    deadline = (time.monotonic() + args.timeout) if args.timeout > 0 else None
    while True:
        rows = store.read_messages(limit=0, since_id=msg["id"], channel="*")
        for r in rows:
            if r.get("reply_to") == msg["id"] and r.get("kind") != "ask_expired":
                if args.json:
                    choice, index = _match_ask_choice(r["body"], choices_list)
                    payload = {
                        "ask_id": msg["id"],
                        "reply_id": r["id"],
                        "by": r["sender"],
                        "choice": choice,
                        "index": index,
                        "body": r["body"],
                        "channel": r.get("channel", ch),
                        "ts": r["ts"],
                    }
                    print(json.dumps(payload, indent=2, ensure_ascii=False))
                else:
                    print(format_message_line(r))
                return 0
        if deadline is not None and time.monotonic() >= deadline:
            print(f"ask #{msg['id']} timed out after {args.timeout:g}s", file=sys.stderr)
            store.post_message(
                sender="board",
                body=f"ask #{msg['id']} timed out after {args.timeout:g}s",
                kind="ask_expired",
                reply_to=msg["id"],
                channel=ch,
            )
            return 124
        time.sleep(0.25)


def cmd_prune(store: BoardStore, args: argparse.Namespace) -> int:
    older_secs = parse_duration_seconds(args.older_than) if args.older_than else None
    deleted = store.prune_messages(
        keep=args.keep,
        days=args.days,
        older_than_secs=older_secs,
        channel=args.channel,
        archive_path=args.archive,
    )
    if args.json:
        print(json.dumps({"deleted": deleted, "keep": args.keep, "days": args.days, "older_than": args.older_than, "channel": args.channel}))
    else:
        print(f"pruned {deleted} message(s)")
    return 0


def cmd_channel(store: BoardStore, args: argparse.Namespace) -> int:
    act = args.ch_action
    if act == "list":
        chans = store.list_channels()
        if args.json:
            print(json.dumps(chans, indent=2, ensure_ascii=False))
            return 0
        for c in chans:
            desc = f" — {c['description']}" if c.get("description") else ""
            print(f"#{c['name']}  msgs={c['msg_count']}  subs={c['sub_count']}{desc}")
        return 0
    if act == "create":
        c = store.create_channel(args.name, description=args.desc or "")
        if args.json:
            print(json.dumps(c, indent=2, ensure_ascii=False))
        else:
            print(f"created #{c['name']}")
        return 0
    if act == "sub":
        member = resolve_caller_sender(store, args.member)
        res = store.subscribe_channel(args.name, member)
        print(f"@{res['member_name']} subscribed to #{res['channel']}")
        return 0
    if act == "unsub":
        member = resolve_caller_sender(store, args.member)
        ok = store.unsubscribe_channel(args.name, member)
        print(f"@{member} unsubscribed from #{store.normalize_channel(args.name)}" if ok else "not subscribed")
        return 0
    return 1


def cmd_wait(store: BoardStore, args: argparse.Namespace) -> int:
    grep_re: Optional[re.Pattern[str]] = None
    if args.grep is not None:
        flags = re.IGNORECASE if args.ignore_case else 0
        try:
            grep_re = re.compile(args.grep, flags)
        except re.error as exc:
            print(f"board wait: invalid --grep regex: {exc}", file=sys.stderr)
            return 2

    ch = getattr(args, "channel", "general")
    target_handle = args.for_name.lstrip("@").lower() if args.for_name else None
    member: Optional[dict[str, Any]] = None
    if args.unread:
        if args.for_name:
            member = store.get_member(args.for_name.lstrip("@"))
            if member is None:
                print(f"board wait: unknown member @{args.for_name.lstrip('@')}", file=sys.stderr)
                return 1
        else:
            member = resolve_member_for_cursor(store, None)

    if args.since is not None:
        cursor = args.since
    elif args.unread:
        cursor = store.get_last_read(member["name"], ch) if member else 0
    else:
        cursor = store.max_message_id()

    poll_interval = max(0.05, float(args.interval))
    timeout = float(args.timeout)
    deadline = (time.monotonic() + timeout) if timeout > 0 else None

    def _matches(m: dict[str, Any]) -> bool:
        if target_handle:
            mentions = json.loads(m.get("mentions_json") or "[]")
            if target_handle not in mentions and "all" not in mentions:
                return False
        if grep_re is not None:
            haystack = f"{m.get('sender', '')} {m.get('kind', '')} {m.get('body', '')}"
            if not grep_re.search(haystack):
                return False
        return True

    try:
        while True:
            candidates = store.read_messages(limit=0, since_id=cursor, channel=ch)
            if candidates:
                cursor = max(m["id"] for m in candidates)
                matched = [m for m in candidates if _matches(m)]
                if matched:
                    if args.unread and member:
                        store.advance_last_read(member["name"], max(m["id"] for m in matched), channel=ch)
                    if args.json:
                        print(json.dumps(matched, indent=2, ensure_ascii=False))
                    else:
                        for m in matched:
                            print(format_message_line(m))
                    return 0

            if deadline is not None and time.monotonic() >= deadline:
                return 124
            sleep_s = poll_interval
            if deadline is not None:
                sleep_s = min(sleep_s, max(0.0, deadline - time.monotonic()))
            if sleep_s > 0:
                time.sleep(sleep_s)
    except KeyboardInterrupt:
        return 130


def cmd_watch(store: BoardStore, args: argparse.Namespace) -> int:
    ch = getattr(args, "channel", "general")
    msgs = store.read_messages(limit=args.limit, channel=ch)
    last_id = 0
    for m in msgs:
        print(format_message_line(m), flush=True)
        last_id = max(last_id, m["id"])
    if args.once:
        return 0
    try:
        while True:
            time.sleep(0.5)
            newer = store.read_messages(limit=0, since_id=last_id, channel=ch)
            for m in newer:
                print(format_message_line(m), flush=True)
                last_id = max(last_id, m["id"])
    except KeyboardInterrupt:
        return 0


def cmd_queue(store: BoardStore, dispatcher: Dispatcher, args: argparse.Namespace) -> int:
    if args.retry is not None:
        store.update_delivery(args.retry, "queued", inc_attempt=False, last_error=None)
        sent, rem = dispatcher.flush_once()
        print(f"retried #{args.retry} (sent={sent}, remaining={rem})")
        return 0
    if args.cancel is not None:
        store.update_delivery(args.cancel, "cancelled", inc_attempt=False, last_error="cancelled by user")
        print(f"cancelled delivery #{args.cancel}")
        return 0
    if args.flush:
        sent, rem = dispatcher.flush_once()
        print(f"flushed: sent={sent}, remaining={rem}")
        return 0

    rows = store.list_deliveries(include_all=args.all)
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("(queue empty)")
        return 0
    for d in rows:
        err_s = f" · {d['last_error']}" if d.get("last_error") else ""
        print(f"d#{d['id']} msg#{d['message_id']} -> @{d['target_name']:<14} {d['status']:<15} att={d['attempts']}{err_s}")
    return 0


def cmd_dock(herdr: PaneDriver, args: argparse.Namespace, local: bool, db_path: Optional[str], board_name: str) -> int:
    if not herdr.enabled:
        print("board dock requires an active pane driver (herdr or tmux)", file=sys.stderr)
        return 1
    cwd = str(Path.cwd())
    ok, pane_id, err = herdr.pane_split(args.direction, args.ratio, cwd=cwd, focus=args.focus)
    if not ok:
        print(f"pane split failed: {err}", file=sys.stderr)
        return 1
    cmd = [sys.executable, os.path.abspath(__file__)]
    if db_path:
        cmd.extend(["--db", db_path])
    elif local:
        cmd.append("--local")
    if getattr(args, "pane_driver", "auto") != "auto":
        cmd.extend(["--pane-driver", args.pane_driver])
    cmd.extend(["--board", board_name, "ui"])
    ok_run, err_run = herdr.pane_run(pane_id, shlex.join(cmd))
    if not ok_run:
        print(f"pane run failed: {err_run}", file=sys.stderr)
        return 1
    print(f"docked board ui in pane {pane_id} ({args.direction}, ratio={args.ratio})")
    return 0


def cmd_edit_msg(store: BoardStore, args: argparse.Namespace) -> int:
    msg = store.edit_message(args.id, args.text)
    if not msg:
        print(f"message #{args.id} not found", file=sys.stderr)
        return 1
    print(f"edited #{msg['id']}: {msg['body']}")
    return 0


def cmd_whoami(store: Any, driver: PaneDriver, args: argparse.Namespace) -> int:
    pane_id = active_pane_id(driver)
    member = store.find_member_by_pane(pane_id) if pane_id else None
    sender = resolve_caller_sender(store, None, driver)
    db_loc = getattr(store, "base_url", None) or str(getattr(store, "db_file", ""))
    info = {
        "sender": sender,
        "member": member,
        "board": store.board_name,
        "db": db_loc,
        "driver": driver.name,
        "driver_enabled": driver.enabled,
        "pane_id": pane_id,
        "human_handles": sorted(get_human_handles()),
    }
    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    reg_s = f"registered (@{member['name']}, status={member['status']})" if member else "unregistered"
    print(f"@{sender} ({reg_s}) · board={store.board_name} · driver={driver.name} ({'on' if driver.enabled else 'off'}) · pane={pane_id or '-'} · store={db_loc}")
    return 0


def cmd_doctor(store: Any, driver: PaneDriver, args: argparse.Namespace) -> int:
    pane_id = active_pane_id(driver)
    bins = {
        "herdr": shutil.which("herdr"),
        "tmux": shutil.which("tmux"),
        "tailscale": shutil.which("tailscale"),
        "notify_send": shutil.which("notify-send"),
        "osascript": shutil.which("osascript"),
    }
    db_info: dict[str, Any] = {}
    state_dir = getattr(store, "state_dir", None)
    db_file = getattr(store, "db_file", None)
    if db_file is not None and hasattr(store, "conn"):
        try:
            u_ver = int(store.conn.execute("PRAGMA user_version").fetchone()[0])
            j_mode = str(store.conn.execute("PRAGMA journal_mode").fetchone()[0])
        except Exception as exc:
            u_ver, j_mode = -1, str(exc)
        db_info = {"path": str(db_file), "exists": Path(db_file).is_file(), "schema_version": u_ver, "journal_mode": j_mode}
    else:
        db_info = {"remote": getattr(store, "base_url", args.remote)}

    tok_file = (Path(state_dir) / "serve.token") if state_dir is not None else None
    serve_token = {
        "env_set": bool(args.token or os.environ.get("BOARD_TOKEN")),
        "token_file": str(tok_file) if tok_file else None,
        "token_file_exists": bool(tok_file and tok_file.is_file()),
    }
    remote_info: dict[str, Any] = {"configured": bool(args.remote), "url": args.remote, "reachable": None}
    if args.remote:
        try:
            r_store = RemoteBoardStore(args.remote, token=args.token, board_name=args.board)
            health = r_store._req("GET", "/v1/health")
            remote_info["reachable"] = bool(health.get("ok"))
        except Exception as exc:
            remote_info["reachable"] = False
            remote_info["error"] = str(exc)

    report = {
        "driver": {"name": driver.name, "enabled": driver.enabled, "pane_id": pane_id},
        "binaries": bins,
        "db": db_info,
        "schema_version": db_info.get("schema_version"),
        "serve_token": serve_token,
        "remote": remote_info,
    }
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(f"driver:  {driver.name} (enabled={driver.enabled}, pane={pane_id or '-'})")
    print("bins:    " + ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in bins.items()))
    print(f"db:      {db_info}")
    print(f"token:   env={serve_token['env_set']} file={serve_token['token_file_exists']}")
    if args.remote:
        print(f"remote:  {args.remote} reachable={remote_info['reachable']}")
    return 0


def cmd_delete_msg(store: BoardStore, args: argparse.Namespace) -> int:
    if store.delete_message(args.id):
        print(f"deleted message #{args.id}")
        return 0
    print(f"message #{args.id} not found", file=sys.stderr)
    return 1


def spawn_compact_bg(
    target: str,
    prompt: str,
    delay: float,
    force: bool,
    local: bool,
    db_path: Optional[str],
    board_name: str,
) -> None:
    cmd = [sys.executable, os.path.abspath(__file__)]
    if db_path:
        cmd.extend(["--db", db_path])
    elif local:
        cmd.append("--local")
    cmd.extend(["--board", board_name, "_compact_bg", "--target", target, "--prompt", prompt, "--delay", f"{delay:.2f}"])
    if force:
        cmd.append("--force")
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def cmd_compact_bg(herdr: HerdrClient, dispatcher: Dispatcher, args: argparse.Namespace) -> int:
    if not herdr.enabled:
        return 0
    if args.delay > 0:
        time.sleep(args.delay)
    if not args.force:
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            agents = herdr.agent_list()
            a = dispatcher._lookup_live_agent(args.target if ":" in args.target else None, args.target, args.target, agents)
            status = a.get("agent_status", "unknown") if a else "unknown"
            if status in ("idle", "done"):
                break
            time.sleep(0.5)
    herdr.agent_prompt(args.target, args.prompt)
    return 0


def execute_compact(
    store: BoardStore,
    dispatcher: Dispatcher,
    herdr: HerdrClient,
    target_arg: str,
    message_text: str,
    sender: str,
    delay: float,
    force: bool,
    local: bool,
    db_path: Optional[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    compact_cmd = f"/compact {message_text}".strip() if message_text else "/compact"
    caller_pane = active_pane_id(herdr)
    tok = target_arg.lstrip("@")
    tok_member = store.get_member(tok)
    is_self = (
        tok == "self"
        or tok == sender
        or (caller_pane is not None and tok == caller_pane)
        or (caller_pane is not None and tok_member is not None and tok_member.get("pane_id") == caller_pane)
    )

    outcomes: list[dict[str, Any]] = []
    if is_self:
        msg = store.post_message(sender=sender, body=f"compact @self ({sender}): {compact_cmd}", kind="compact")
        if not herdr.enabled:
            outcomes.append({"target": sender, "status": "logged_only"})
            return msg, outcomes
        agents = herdr.agent_list()
        a = dispatcher._lookup_live_agent(caller_pane, sender, sender, agents)
        herdr_target = (a.get("name") or a.get("pane_id")) if a else (caller_pane or sender)
        spawn_compact_bg(herdr_target, compact_cmd, delay, force, local, db_path, store.board_name)
        outcomes.append({"target": sender, "herdr_target": herdr_target, "status": "scheduled_self", "delay": delay})
        return msg, outcomes

    agents = herdr.agent_list() if herdr.enabled else []
    if tok == "all":
        targets = [
            m["name"]
            for m in store.list_members()
            if m["name"] != sender and not (caller_pane and m.get("pane_id") == caller_pane)
        ]
        msg = store.post_message(sender=sender, body=f"compact @all: {compact_cmd}", kind="compact", mentions=["all"])
    else:
        targets = [tok]
        msg = store.post_message(sender=sender, body=f"compact @{tok}: {compact_cmd}", kind="compact", mentions=[tok])

    if not herdr.enabled:
        for t in targets:
            outcomes.append({"target": t, "status": "logged_only"})
        return msg, outcomes

    for t in targets:
        t_name, herdr_target, status = dispatcher._resolve_target(t, agents)
        m_rec = store.get_member(t_name)
        t_machine = (m_rec.get("machine") or None) if m_rec else None
        if not herdr_target or (tok == "all" and status in ("offline", "unknown") and not force):
            outcomes.append({"target": t_name, "status": "skipped", "reason": status})
            continue
        if status in ("idle", "done") or force:
            ok, err = herdr.agent_prompt(herdr_target, compact_cmd, machine=t_machine)
            outcomes.append({"target": t_name, "herdr_target": herdr_target, "status": "sent" if ok else "failed", "error": err or None})
        else:
            spawn_compact_bg(herdr_target, compact_cmd, 0.0, False, local, db_path, store.board_name)
            outcomes.append({"target": t_name, "herdr_target": herdr_target, "status": "queued_bg"})
    return msg, outcomes


def cmd_compact(
    store: BoardStore,
    dispatcher: Dispatcher,
    herdr: HerdrClient,
    args: argparse.Namespace,
) -> int:
    sender = resolve_caller_sender(store, args.sender)
    msg_text = " ".join(args.message).strip()
    if isinstance(store, RemoteBoardStore):
        msg, outcomes = store.compact(
            target_arg=args.target,
            message_text=msg_text,
            sender=sender,
            delay=args.delay,
            force=args.force,
        )
    else:
        msg, outcomes = execute_compact(
            store,
            dispatcher,
            herdr,
            args.target,
            msg_text,
            sender,
            args.delay,
            args.force,
            args.local,
            args.db,
        )
    if args.json:
        print(json.dumps({"message": msg, "outcomes": outcomes}, indent=2, ensure_ascii=False))
        return 0
    print(format_message_line(msg))
    for o in outcomes:
        extra = f" ({o['reason']})" if o.get("reason") else (f" ({o['error']})" if o.get("error") else "")
        print(f"  -> @{o['target']}: {o['status']}{extra}")
    return 0


# ---------------------------------------------------------------------------
# Curses Helpers & Theme
# ---------------------------------------------------------------------------

def safe_add(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    avail = w - x
    if avail <= 0 or not text:
        return
    clipped = text[:avail]
    if y == h - 1 and x + len(clipped) >= w:
        clipped = clipped[: max(0, avail - 1)]
    if not clipped:
        return
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def init_theme(no_color: bool) -> dict[str, int]:
    use_color = not no_color and curses.has_colors()
    if not use_color:
        return {
            "accent": curses.A_BOLD,
            "ok": curses.A_NORMAL,
            "warn": curses.A_BOLD,
            "err": curses.A_BOLD,
            "dim": curses.A_DIM,
            "sel": curses.A_REVERSE,
            "normal": curses.A_NORMAL,
        }
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK

    is_256 = curses.COLORS >= 256
    curses.init_pair(1, 109 if is_256 else curses.COLOR_CYAN, bg)
    curses.init_pair(2, 114 if is_256 else curses.COLOR_GREEN, bg)
    curses.init_pair(3, 214 if is_256 else curses.COLOR_YELLOW, bg)
    curses.init_pair(4, 203 if is_256 else curses.COLOR_RED, bg)
    curses.init_pair(5, curses.COLOR_WHITE, bg)
    curses.init_pair(6, curses.COLOR_BLACK, 109 if is_256 else curses.COLOR_CYAN)
    curses.init_pair(7, 111 if is_256 else curses.COLOR_BLUE, bg)
    curses.init_pair(8, 183 if is_256 else curses.COLOR_MAGENTA, bg)
    curses.init_pair(9, 210 if is_256 else curses.COLOR_RED, bg)
    name_palette = [
        curses.color_pair(1) | curses.A_BOLD,
        curses.color_pair(2) | curses.A_BOLD,
        curses.color_pair(3) | curses.A_BOLD,
        curses.color_pair(7) | curses.A_BOLD,
        curses.color_pair(8) | curses.A_BOLD,
        curses.color_pair(9) | curses.A_BOLD,
    ]
    return {
        "accent": curses.color_pair(1) | curses.A_BOLD,
        "ok": curses.color_pair(2),
        "warn": curses.color_pair(3),
        "err": curses.color_pair(4) | curses.A_BOLD,
        "dim": curses.color_pair(5) | curses.A_DIM,
        "sel": curses.color_pair(6) | curses.A_BOLD,
        "normal": curses.A_NORMAL,
        "names": name_palette,
    }


def read_key(win: curses.window) -> int | str:
    """Non-blocking-safe key reader supporting both get_wch() and getch()."""
    try:
        ch = win.get_wch() if hasattr(win, "get_wch") else win.getch()
        return -1 if ch is None else ch
    except curses.error:
        return -1


def prompt_inline(stdscr: curses.window, theme: dict[str, int], label: str, initial: str = "") -> Optional[str]:
    """Single-line modal prompt at the bottom row. Returns None on Esc."""
    buf = list(initial)
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    stdscr.nodelay(False)
    try:
        while True:
            h, w = stdscr.getmaxyx()
            y = max(0, h - 1)
            safe_add(stdscr, y, 0, " " * max(0, w - 1), theme["normal"])
            text = f"{label}{''.join(buf)}"
            if len(text) > w - 2:
                text = text[-(w - 2) :]
            safe_add(stdscr, y, 0, text, theme["accent"])
            try:
                stdscr.move(y, min(max(0, w - 2), len(text)))
            except curses.error:
                pass
            stdscr.refresh()
            ch = stdscr.get_wch() if hasattr(stdscr, "get_wch") else stdscr.getch()
            if ch in ("\x1b", 27):
                return None
            if ch in ("\n", "\r", 10, 13, curses.KEY_ENTER):
                return "".join(buf)
            if ch in (curses.KEY_BACKSPACE, "\b", "\x7f", 127, 8):
                if buf:
                    buf.pop()
            elif isinstance(ch, str) and ch.isprintable():
                buf.append(ch)
            elif isinstance(ch, int) and 32 <= ch < 127:
                buf.append(chr(ch))
    finally:
        stdscr.nodelay(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass


# ---------------------------------------------------------------------------
# Micro SQLite Viewer/Editor (--edit)
# ---------------------------------------------------------------------------

class EditViewerTUI:
    TABS = ("messages", "deliveries", "members")

    def __init__(self, store: BoardStore, dispatcher: Dispatcher, theme: dict[str, int]) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.theme = theme
        self.tab_idx = 0
        self.cursor = 0
        self.scroll = 0
        self.filter_text = ""
        self.status_msg = ""

    def _fetch_rows(self) -> list[dict[str, Any]]:
        tab = self.TABS[self.tab_idx]
        if tab == "messages":
            rows = self.store.read_messages(limit=500, all_boards=True)
            rows.reverse()
        elif tab == "deliveries":
            rows = self.store.list_deliveries(include_all=True, limit=500)
        else:
            rows = self.store.list_members(all_boards=True)

        if self.filter_text:
            q = self.filter_text.lower()
            rows = [r for r in rows if q in json.dumps(r, default=str).lower()]
        return rows

    def _format_row(self, row: dict[str, Any]) -> str:
        tab = self.TABS[self.tab_idx]
        if tab == "messages":
            return f"#{row['id']:<4} {fmt_ts(float(row['ts']))} @{row['sender']:<12} {row['body']}"
        if tab == "deliveries":
            return f"d#{row['id']:<4} m#{row['message_id']:<4} -> @{row['target_name']:<12} {row['status']:<9} att={row['attempts']} {row.get('last_error') or ''}"
        return f"@{row['name']:<14} {row['status']:<8} pane={row.get('pane_id') or '-':<7} {row.get('role') or ''}"

    def _maybe_ensure_flush(self, pending: list[dict[str, Any]], now: Optional[float] = None) -> bool:
        """Throttled non-blocking watchdog: ensure background _flush runs when pending deliveries exist."""
        if not self.herdr.enabled:
            return False
        has_actionable = any(
            d.get("status") in ("queued", "blocked", "deferred_typing") for d in pending
        )
        if not has_actionable:
            return False
        ts = time.monotonic() if now is None else now
        if self._last_flush_kick > 0.0 and (ts - self._last_flush_kick) < self.FLUSH_WATCHDOG_INTERVAL_S:
            return False
        if hasattr(self.dispatcher, "spawn_background_flush"):
            self.dispatcher.spawn_background_flush()
            self._last_flush_kick = ts
            return True
        return False

    def run(self, stdscr: curses.window) -> None:
        stdscr.nodelay(True)
        stdscr.keypad(True)
        while True:
            rows = self._fetch_rows()
            if rows:
                self.cursor = max(0, min(self.cursor, len(rows) - 1))
            else:
                self.cursor = 0

            stdscr.erase()
            h, w = stdscr.getmaxyx()
            self._draw(stdscr, h, w, rows)
            stdscr.refresh()

            ch = stdscr.getch()
            if ch == -1:
                time.sleep(0.04)
                continue
            if ch in (ord("q"), ord("Q"), 27):
                return
            if ch == curses.KEY_RESIZE:
                continue
            if ch == curses.KEY_MOUSE:
                try:
                    _, _, _, _, bstate = curses.getmouse()
                except curses.error:
                    continue
                if bstate & getattr(curses, "BUTTON4_PRESSED", 0):
                    self.cursor = max(0, self.cursor - 3)
                elif bstate & getattr(curses, "BUTTON5_PRESSED", 0):
                    self.cursor = min(max(0, len(rows) - 1), self.cursor + 3)
                continue
            if ch in (9, curses.KEY_RIGHT, ord("l")):
                self.tab_idx = (self.tab_idx + 1) % len(self.TABS)
                self.cursor = 0
                self.scroll = 0
                continue
            if ch in (curses.KEY_LEFT, ord("h")):
                self.tab_idx = (self.tab_idx - 1) % len(self.TABS)
                self.cursor = 0
                self.scroll = 0
                continue
            if ch in (ord("1"), ord("2"), ord("3")):
                self.tab_idx = ch - ord("1")
                self.cursor = 0
                self.scroll = 0
                continue
            if ch in (curses.KEY_UP, ord("k")):
                self.cursor = max(0, self.cursor - 1)
                continue
            if ch in (curses.KEY_DOWN, ord("j")):
                self.cursor = min(max(0, len(rows) - 1), self.cursor + 1)
                continue
            if ch == curses.KEY_PPAGE:
                self.cursor = max(0, self.cursor - max(1, h - 10))
                continue
            if ch == curses.KEY_NPAGE:
                self.cursor = min(max(0, len(rows) - 1), self.cursor + max(1, h - 10))
                continue
            if ch == ord("/"):
                val = prompt_inline(stdscr, self.theme, "filter: ", self.filter_text)
                if val is not None:
                    self.filter_text = val
                    self.cursor = 0
                continue
            if not rows:
                continue

            cur = rows[self.cursor]
            tab = self.TABS[self.tab_idx]
            if ch == ord("e") and tab == "messages":
                new_body = prompt_inline(stdscr, self.theme, f"edit #{cur['id']}: ", cur["body"])
                if new_body is not None and new_body.strip():
                    self.store.edit_message(cur["id"], new_body.strip())
                    self.status_msg = f"updated message #{cur['id']}"
            elif ch == ord("d"):
                ans = prompt_inline(stdscr, self.theme, f"delete {tab[:-1]}? [y/N]: ")
                if ans and ans.strip().lower() in ("y", "yes"):
                    if tab == "messages":
                        self.store.delete_message(cur["id"])
                        self.status_msg = f"deleted message #{cur['id']}"
                    elif tab == "deliveries":
                        self.store.delete_delivery(cur["id"])
                        self.status_msg = f"deleted delivery #{cur['id']}"
                    else:
                        self.store.unregister_member(cur["name"])
                        self.status_msg = f"deleted member @{cur['name']}"
            elif ch == ord("r") and tab == "deliveries":
                self.store.update_delivery(cur["id"], "queued", inc_attempt=False, last_error=None)
                sent, rem = self.dispatcher.flush_once()
                self.status_msg = f"retried d#{cur['id']} (sent={sent}, rem={rem})"
            elif ch == ord("x") and tab == "deliveries":
                self.store.update_delivery(cur["id"], "cancelled", inc_attempt=False, last_error="cancelled in viewer")
                self.status_msg = f"cancelled d#{cur['id']}"

    def _draw(self, win: curses.window, h: int, w: int, rows: list[dict[str, Any]]) -> None:
        t_acc = self.theme.get("accent", 0)
        t_dim = self.theme.get("dim", 0)
        t_sel = self.theme.get("sel", 0)
        t_norm = self.theme.get("normal", 0)
        if h < 4 or w < 12:
            safe_add(win, 0, 0, f"db:{self.TABS[self.tab_idx]}({len(rows)})", t_acc)
            return

        # Header + tabs
        tab_parts = []
        for idx, name in enumerate(self.TABS):
            tag = f"[{idx + 1}:{name}]" if idx == self.tab_idx else f" {idx + 1}:{name} "
            tab_parts.append(tag)
        hdr = f"SQLite Edit  {' '.join(tab_parts)}"
        if self.filter_text:
            hdr += f"  /{self.filter_text}"
        safe_add(win, 0, 1, hdr, t_acc)
        safe_add(win, 1, 0, "─" * w, t_dim)

        detail_h = 4 if h >= 14 else 0
        list_top = 2
        footer_y = h - 1
        list_h = max(1, footer_y - list_top - detail_h)

        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + list_h:
            self.scroll = self.cursor - list_h + 1

        visible = rows[self.scroll : self.scroll + list_h]
        for i, row in enumerate(visible):
            abs_i = self.scroll + i
            attr = t_sel if abs_i == self.cursor else t_norm
            line = self._format_row(row)
            if abs_i == self.cursor:
                line = line.ljust(max(0, w - 2))
            safe_add(win, list_top + i, 1, line, attr)

        if detail_h > 0 and rows:
            dy = list_top + list_h
            safe_add(win, dy, 0, "─" * w, t_dim)
            detail_json = json.dumps(rows[self.cursor], ensure_ascii=False, default=str)
            for k in range(detail_h - 1):
                chunk = detail_json[k * max(1, w - 2) : (k + 1) * max(1, w - 2)]
                safe_add(win, dy + 1 + k, 1, chunk, t_dim)

        footer = self.status_msg or "Tab/1-3 switch · ↑↓ nav · / filter · e edit · d del · r retry · x cancel · q back"
        safe_add(win, footer_y, 1, footer, t_dim)


# ---------------------------------------------------------------------------
# Main Board TUI
# ---------------------------------------------------------------------------

class BoardTUI:
    FLUSH_WATCHDOG_INTERVAL_S: float = 5.0

    def __init__(
        self,
        store: BoardStore,
        dispatcher: Dispatcher,
        herdr: HerdrClient,
        theme: dict[str, int],
        scope_label: str,
        sender: Optional[str] = None,
    ) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.herdr = herdr
        self.theme = theme
        self.scope_label = scope_label
        self.sender = sender.strip().lstrip("@") if sender else default_human_handle()
        self.show_roster = True
        self.active_channel = "general"
        self.cursor_pos = 0
        self.sticky_targets: list[str] = []
        self.to_picker_open = False
        self.to_picker_idx = 0
        self.last_beeped_id = 0
        self._last_flush_kick: float = 0.0
        self._click_regions: list[tuple[int, int, int, str, str]] = []  # (y, x1, x2, kind, val)
        self.channel_last_seen: dict[str, int] = {}
        self.scroll_offset = 0
        self.follow = True
        self.input_buf: list[str] = []
        self.popup_idx = 0
        self.popup_dismissed = False
        self.notice = ""
        self.overlay_lines: Optional[tuple[str, list[str]]] = None
        self.overlay_scroll = 0
        self._in_paste = False
        self.mention_multi: set[str] = set()
        self.cmd_freq: dict[str, int] = {}
        self._no_arg_slash = {
            "/quit", "/help", "/queue", "/settings", "/y", "/n",
            "/ok", "/dismiss", "/archive", "/all", "/follow",
        }

    def _popup_items(self, members: list[dict[str, Any]]) -> tuple[str, str, list[tuple[str, str, str]]]:
        """Return (mode, prefix, [(insert_text, label, desc)])."""
        if self.popup_dismissed:
            return "", "", []
        text = "".join(self.input_buf)
        if text.startswith("/"):
            token = text.split(" ", 1)[0]
            if " " not in text:
                reply_cmds = {"/y", "/n", "/r", "/ok", "/dismiss"}
                has_attn = bool(self._open_attentions())
                matched = [
                    (idx, cmd, desc)
                    for idx, (cmd, desc) in enumerate(SLASH_COMMANDS)
                    if cmd.startswith(token) and (has_attn or cmd not in reply_cmds)
                ]
                matched.sort(
                    key=lambda row: (
                        0 if (has_attn and row[1] in reply_cmds) else 1,
                        -self.cmd_freq.get(row[1], 0),
                        row[0],
                    )
                )
                items = [(cmd + " ", cmd, desc) for _, cmd, desc in matched]
                return "slash", token, items
        m = re.search(r"(?:^|\s)(@[a-zA-Z0-9_-]*)$", text)
        if m:
            tok = m.group(1)
            q = tok[1:].lower()
            items: list[tuple[str, str, str]] = []
            for mem in members:
                if mem["name"].lower().startswith(q):
                    glyph = STATUS_GLYPHS.get(mem["status"], "◌")
                    handle = f"@{mem['name']}"
                    mark = "[x] " if handle in self.mention_multi else ""
                    items.append((f"{handle} ", f"{mark}{glyph} {handle}", mem.get("role") or mem["status"]))
            if "all".startswith(q):
                mark = "[x] " if "@all" in self.mention_multi else ""
                items.append(("@all ", f"{mark}✦ @all", "notify all registered members"))
            return "mention", tok, items
        return "", "", []

    def _apply_autocomplete(self, mode: str, prefix: str, insert_text: str) -> None:
        text = "".join(self.input_buf)
        if mode == "slash":
            self.input_buf = list(insert_text)
        elif mode == "mention":
            head = text[: len(text) - len(prefix)]
            self.input_buf = list(head + insert_text)
        self.cursor_pos = len(self.input_buf)
        self.popup_idx = 0

    def _handle_slash(self, stdscr: curses.window, line: str) -> bool:
        """Execute slash command. Returns False to quit TUI."""
        parts = line.strip().split()
        cmd = parts[0].lower()
        self.cmd_freq[cmd] = self.cmd_freq.get(cmd, 0) + 1
        arg1 = parts[1] if len(parts) > 1 else ""

        if cmd in ("/quit", "/q", "/exit"):
            return False
        if cmd == "/settings":
            chans = ", ".join(f"#{c['name']}" for c in self.store.list_channels()) or "#general"
            self.overlay_lines = (
                "SETTINGS & MANAGEMENT",
                [
                    f"Handle:  @{self.sender}   (change: /nick <handle>)",
                    f"Board:   {self.store.board_name}   (switch/new: /board <name>)",
                    f"Channel: #{self.active_channel}   (all: {chans})",
                    "",
                    "Commands:",
                    "  /nick <handle>          Change your sender handle",
                    "  /board <name>           Switch or create board",
                    "  /ch <name>              Switch or create channel",
                    "  /channel <name>         Switch or create channel",
                    "  /archive [prune]        Snapshot DB + export JSONL",
                    "  /clear confirm          Clear active channel messages",
                    "  /queue                  Inspect delivery queue",
                    "  /edit                   Open SQLite viewer/editor",
                ],
            )
            self.overlay_scroll = 0
            return True
        if cmd == "/nick":
            if not arg1:
                self.notice = f"current handle: @{self.sender} (usage: /nick <handle>)"
            else:
                cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "", arg1.strip().lstrip("@"))
                if not cleaned:
                    self.notice = "invalid handle (use letters, digits, _, -, .)"
                else:
                    self.sender = cleaned
                    self.notice = f"handle set to @{self.sender}"
            return True
        if cmd == "/channel":
            target_ch = arg1.lstrip("#") if arg1 else ""
            if target_ch:
                self.active_channel = target_ch
                self.scroll_offset = 0
                self.follow = True
                self.notice = f"channel: #{self.active_channel}"
            else:
                self.notice = "usage: /channel <name>"
            return True
        if cmd == "/archive":
            state_dir = getattr(self.store, "state_dir", None)
            ts_tag = time.strftime("%Y%m%d-%H%M%S")
            if state_dir is not None and hasattr(self.store, "conn"):
                arch_dir = Path(state_dir) / "archive"
                arch_dir.mkdir(parents=True, exist_ok=True)
                out_db = arch_dir / f"{self.store.board_name}-{ts_tag}.db"
                out_jsonl = arch_dir / f"{self.store.board_name}-{ts_tag}.jsonl"
                with sqlite3.connect(str(out_db)) as bak_conn:
                    self.store.conn.backup(bak_conn)
                msgs = self.store.read_messages(since_id=0, limit=0, channel="*")
                out_jsonl.write_text(
                    "\n".join(json.dumps(m, default=str) for m in msgs) + ("\n" if msgs else ""),
                    encoding="utf-8",
                )
                if arg1.lower() == "prune":
                    with self.store.conn:
                        self.store.conn.execute(
                            "DELETE FROM deliveries WHERE message_id IN (SELECT id FROM messages WHERE board = ?)",
                            (self.store.board_name,),
                        )
                        self.store.conn.execute(
                            "DELETE FROM dismissed_attentions WHERE message_id IN (SELECT id FROM messages WHERE board = ?)",
                            (self.store.board_name,),
                        )
                        self.store.conn.execute("DELETE FROM messages WHERE board = ?", (self.store.board_name,))
                    self.notice = f"archived {len(msgs)} msgs ({out_db.name}) & pruned"
                else:
                    self.notice = f"archived {len(msgs)} msgs -> {out_db.name}"
            else:
                self.notice = "archive unavailable on remote store"
            return True
        if cmd == "/clear":
            if arg1.lower() != "confirm":
                self.notice = "type '/clear confirm' to delete active channel messages"
                return True
            if hasattr(self.store, "conn"):
                with self.store.conn:
                    self.store.conn.execute(
                        "DELETE FROM deliveries WHERE message_id IN (SELECT id FROM messages WHERE board = ? AND channel = ?)",
                        (self.store.board_name, self.active_channel),
                    )
                    self.store.conn.execute(
                        "DELETE FROM dismissed_attentions WHERE message_id IN (SELECT id FROM messages WHERE board = ? AND channel = ?)",
                        (self.store.board_name, self.active_channel),
                    )
                    self.store.conn.execute(
                        "DELETE FROM messages WHERE board = ? AND channel = ?",
                        (self.store.board_name, self.active_channel),
                    )
                self.scroll_offset = 0
                self.follow = True
                self.notice = f"cleared #{self.active_channel} on {self.store.board_name}"
            else:
                self.notice = "clear unavailable on remote store"
            return True
        if cmd == "/roster":
            self.show_roster = not self.show_roster
            self.notice = f"roster {'shown' if self.show_roster else 'hidden'}"
            return True
        if cmd == "/sync":
            self.dispatcher.sync_members_with_herdr()
            self.notice = "synced members with pane driver"
            return True
        if cmd == "/board":
            if arg1:
                is_existing = self.store.board_has_activity(arg1) if hasattr(self.store, "board_has_activity") else True
                self.store.board_name = arg1
                self.scroll_offset = 0
                self.follow = True
                self.notice = f"switched to board '{arg1}'" if is_existing else f"switched to new board '{arg1}'"
            else:
                self.notice = f"current board: {self.store.board_name}"
            return True
        if cmd == "/edit":
            EditViewerTUI(self.store, self.dispatcher, self.theme).run(stdscr)
            return True
        if cmd == "/queue":
            rows = self.store.list_deliveries(include_all=False)
            lines = [f"d#{r['id']} m#{r['message_id']} -> @{r['target_name']} [{r['status']}] {r.get('last_error') or ''}" for r in rows]
            self.overlay_lines = ("DELIVERY QUEUE", lines or ["(queue empty)"])
            self.overlay_scroll = 0
            return True
        if cmd == "/focus":
            if not arg1:
                self.notice = "usage: /focus <target>"
                return True
            ok, err = self.herdr.agent_focus(arg1.lstrip("@"))
            self.notice = f"focused {arg1}" if ok else f"focus failed: {err}"
            return True
        if cmd == "/compact":
            if not arg1:
                self.notice = "usage: /compact <target|all|self> [message]"
                return True
            msg_text = " ".join(parts[2:]).strip()
            sender = self.sender
            _, outcomes = execute_compact(
                self.store,
                self.dispatcher,
                self.herdr,
                arg1,
                msg_text,
                sender,
                2.0,
                False,
                self.dispatcher.local,
                self.dispatcher.db_path,
            )
            summary = ", ".join(f"@{o['target']}:{o['status']}" for o in outcomes) or "none"
            self.notice = f"compact {arg1} ({summary})"
            return True
        if cmd == "/peek":
            if not arg1:
                self.notice = "usage: /peek <target>"
                return True
            ok, out = self.herdr.agent_read(arg1.lstrip("@"), lines=30)
            self.overlay_lines = (f"PEEK @{arg1.lstrip('@')}", (out.splitlines() if ok else [f"error: {out}"]))
            self.overlay_scroll = 0
            return True
        if cmd == "/spawn":
            if not arg1:
                self.notice = "usage: /spawn <name> [kind]"
                return True
            if not self.herdr.enabled:
                self.notice = "spawn requires an active pane driver (herdr or tmux)"
                return True
            spawn_name = sanitize_handle(arg1)
            kind = parts[2] if len(parts) > 2 else os.environ.get("BOARD_DEFAULT_AGENT", "agent")
            ok_s, pane_id, err_s = self.herdr.pane_split("right", 0.5, str(Path.cwd()), focus=False)
            if not ok_s:
                self.notice = f"split failed: {err_s}"
                return True
            ok_a, err_a = self.herdr.agent_start(spawn_name, kind, pane_id)
            if ok_a:
                self.store.register_member(spawn_name, pane_id=pane_id, agent_kind=kind, herdr_name=spawn_name, cwd=str(Path.cwd()), status="idle")
                self.notice = f"spawned @{spawn_name} ({kind}) in {pane_id}"
            else:
                self.notice = f"agent start failed: {err_a}"
            return True
        if cmd == "/help":
            self.overlay_lines = (
                "BOARD HELP",
                [
                    "Enter: post message / run slash cmd",
                    "Ctrl-J: insert newline in message",
                    "Tab: autocomplete /command or @mention",
                    "1-9 / y / n (empty input): quick-answer pending ask",
                    "Alt+1..9: switch channel · Ctrl-T: sticky @target",
                    "Ctrl-R: toggle roster · Esc: clear/close · Ctrl-Q: quit",
                    "↑/↓ / PgUp/PgDn: scroll history (or popup/overlay)",
                    *[f"  {c:<10} {d}" for c, d in SLASH_COMMANDS],
                ],
            )
            self.overlay_scroll = 0
            return True
        if cmd in ("/ch", "/channel"):
            if not arg1:
                chans = ", ".join(f"#{c['name']}" for c in self.store.list_channels())
                self.notice = f"channel: #{self.active_channel} ({chans})"
            else:
                ch = self.store.normalize_channel(arg1)
                self.store.create_channel(ch)
                self.active_channel = ch
                self.follow = True
                self.scroll_offset = 0
                self.notice = f"switched to #{ch}"
            return True
        if cmd == "/to":
            self.to_picker_open = True
            self.to_picker_idx = 0
            return True
        if cmd in ("/y", "/n", "/r", "/ok") or (len(cmd) == 2 and cmd[0] == "/" and cmd[1].isdigit()):
            attns = self._open_attentions()
            attn = attns[0] if attns else None
            if not attn:
                self.notice = f"no pending @human/@user attention in #{self.active_channel}"
                return True
            if cmd == "/ok":
                if hasattr(self.store, "dismiss_attention"):
                    self.store.dismiss_attention(attn["id"])
                self.notice = f"dismissed #{attn['id']}"
                return True
            choices = self._parse_ask_choices(attn)
            rest = line.strip().split(None, 1)[1] if len(parts) > 1 else ""
            if len(cmd) == 2 and cmd[1].isdigit():
                idx = int(cmd[1]) - 1
                reply_body = choices[idx] if 0 <= idx < len(choices) else cmd[1]
            else:
                reply_body = "yes" if cmd == "/y" else ("no" if cmd == "/n" else (rest or "ack"))
            msg = self.store.post_message(
                sender=self.sender,
                body=f"@{attn['sender']} {reply_body}",
                kind="hitl_reply",
                reply_to=attn["id"],
                channel=attn.get("channel") or self.active_channel,
            )
            self.dispatcher.dispatch_message(msg)
            self.notice = f"replied #{msg['id']} -> #{attn['id']}"
            return True
        self.notice = f"unknown command: {cmd}"
        return True

    def _maybe_ensure_flush(self, pending: list[dict[str, Any]], now: Optional[float] = None) -> bool:
        """Throttled non-blocking watchdog: ensure background _flush runs when pending deliveries exist."""
        if not self.herdr.enabled:
            return False
        has_actionable = any(
            d.get("status") in ("queued", "blocked", "deferred_typing") for d in pending
        )
        if not has_actionable:
            return False
        ts = time.monotonic() if now is None else now
        if self._last_flush_kick > 0.0 and (ts - self._last_flush_kick) < self.FLUSH_WATCHDOG_INTERVAL_S:
            return False
        if hasattr(self.dispatcher, "spawn_background_flush"):
            self.dispatcher.spawn_background_flush()
            self._last_flush_kick = ts
            return True
        return False

    def run(self, stdscr: curses.window) -> None:
        try:
            curses.set_escdelay(25)
        except Exception:
            pass
        try:
            curses.nonl()
        except Exception:
            pass
        try:
            curses.raw()
        except Exception:
            pass
        stdscr.timeout(250)
        stdscr.keypad(True)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except curses.error:
            pass
        if sys.stdout.isatty():
            try:
                sys.stdout.write("\x1b[?2004h")
                sys.stdout.flush()
            except OSError:
                pass

        last_sync = 0.0
        last_ver = -1
        last_board = ""
        last_channel = ""
        dirty = True
        members: list[dict[str, Any]] = []
        messages: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        max_scroll = 0

        try:
            while True:
                now = time.monotonic()
                if self.herdr.enabled and (now - last_sync) >= 3.0:
                    self.dispatcher.sync_members_with_herdr()
                    last_sync = now
                    dirty = True

                cur_ver = self.store.data_version() if hasattr(self.store, "data_version") else -1
                if (
                    dirty
                    or cur_ver != last_ver
                    or self.store.board_name != last_board
                    or self.active_channel != last_channel
                ):
                    members = self.store.list_members()
                    messages = self.store.read_messages(limit=300, channel=self.active_channel)
                    pending = self.store.list_deliveries(include_all=False)
                    last_ver = cur_ver
                    last_board = self.store.board_name
                    last_channel = self.active_channel

                    stdscr.erase()
                    h, w = stdscr.getmaxyx()
                    try:
                        curses.curs_set(0 if (self.overlay_lines is not None or h < 6 or w < 12) else 1)
                    except curses.error:
                        pass
                    max_scroll = self._draw(stdscr, h, w, members, messages, pending)
                    stdscr.refresh()
                    dirty = False

                self._maybe_ensure_flush(pending, now=now)

                ch = read_key(stdscr)
                if ch == -1:
                    continue
                dirty = True
                h, w = stdscr.getmaxyx()
                if ch == curses.KEY_RESIZE:
                    continue
                if ch == curses.KEY_MOUSE:
                    try:
                        _, mx, my, _, bstate = curses.getmouse()
                    except curses.error:
                        continue
                    if bstate & getattr(curses, "BUTTON4_PRESSED", 0):
                        self.follow = False
                        self.scroll_offset = min(max_scroll, self.scroll_offset + 3)
                        continue
                    if bstate & getattr(curses, "BUTTON5_PRESSED", 0):
                        self.scroll_offset = max(0, self.scroll_offset - 3)
                        if self.scroll_offset == 0:
                            self.follow = True
                        continue
                    for ry, rx1, rx2, rkind, rval in self._click_regions:
                        if my == ry and rx1 <= mx <= rx2:
                            if rkind == "channel":
                                self.active_channel = rval
                                self.follow = True
                                self.scroll_offset = 0
                                self.notice = f"switched to #{rval}"
                            elif rkind == "roster_toggle":
                                if rval in self.sticky_targets:
                                    self.sticky_targets.remove(rval)
                                else:
                                    self.sticky_targets.append(rval)
                                self.notice = (
                                    "to: " + " ".join(f"@{t}" for t in self.sticky_targets)
                                    if self.sticky_targets
                                    else "sticky @targets cleared"
                                )
                            elif rkind == "attn_opt":
                                self._handle_slash(stdscr, rval)
                            elif rkind == "attn_ok":
                                self._handle_slash(stdscr, "/ok")
                            elif rkind == "open_queue":
                                self._handle_slash(stdscr, "/queue")
                            break
                    continue

                if self.to_picker_open:
                    m_names = [m["name"] for m in members]
                    if ch in ("\x1b", 27, "\n", "\r", 10, 13, "\x14", 20):
                        self.to_picker_open = False
                    elif ch == curses.KEY_UP and m_names:
                        self.to_picker_idx = (self.to_picker_idx - 1) % len(m_names)
                    elif ch == curses.KEY_DOWN and m_names:
                        self.to_picker_idx = (self.to_picker_idx + 1) % len(m_names)
                    elif ch in (" ", ord(" ")) and m_names:
                        name = m_names[self.to_picker_idx % len(m_names)]
                        if name in self.sticky_targets:
                            self.sticky_targets.remove(name)
                        else:
                            self.sticky_targets.append(name)
                    elif ch in ("c", "C", ord("c"), ord("C")):
                        self.sticky_targets.clear()
                    continue

                if self.overlay_lines is not None:
                    _, olines = self.overlay_lines
                    inner_h = max(1, min(h - 4, max(5, len(olines) + 3)) - 2)
                    max_ov_scroll = max(0, len(olines) - inner_h)
                    if ch in ("\x1b", 27, "q", "Q", "\n", "\r", 10, 13):
                        self.overlay_lines = None
                        self.overlay_scroll = 0
                    elif ch in (curses.KEY_DOWN, "j", ord("j")):
                        self.overlay_scroll = min(max_ov_scroll, self.overlay_scroll + 1)
                    elif ch in (curses.KEY_UP, "k", ord("k")):
                        self.overlay_scroll = max(0, self.overlay_scroll - 1)
                    elif ch == curses.KEY_NPAGE:
                        self.overlay_scroll = min(max_ov_scroll, self.overlay_scroll + inner_h)
                    elif ch == curses.KEY_PPAGE:
                        self.overlay_scroll = max(0, self.overlay_scroll - inner_h)
                    continue

                if ch in ("\x03", 3, "\x11", 17):  # Ctrl-C / Ctrl-Q
                    return

                mode, prefix, items = self._popup_items(members)
                if ch in ("\x1b", 27):
                    stdscr.timeout(0)
                    nxt = read_key(stdscr)
                    if nxt == "[" or nxt == ord("["):
                        seq: list[str] = []
                        for _ in range(16):
                            c2 = read_key(stdscr)
                            if c2 == -1:
                                break
                            c2s = chr(c2) if isinstance(c2, int) else str(c2)
                            seq.append(c2s)
                            if c2s.isalpha() or c2s == "~":
                                break
                        stdscr.timeout(250)
                        seq_s = "".join(seq)
                        if seq_s == "200~":
                            self._in_paste = True
                            continue
                        if seq_s == "201~":
                            self._in_paste = False
                            continue
                        continue
                    stdscr.timeout(250)
                    if isinstance(nxt, str) and nxt.isdigit() and nxt != "0":
                        idx = int(nxt) - 1
                        chans = self.store.list_channels()
                        if 0 <= idx < len(chans):
                            self.active_channel = chans[idx]["name"]
                            self.follow = True
                            self.scroll_offset = 0
                            self.notice = f"switched to #{self.active_channel}"
                        continue
                    if items:
                        self.popup_dismissed = True
                    elif self.input_buf:
                        self.input_buf.clear()
                        self.cursor_pos = 0
                    elif self.sticky_targets:
                        self.sticky_targets.clear()
                        self.notice = "sticky @targets cleared"
                    continue
                if ch == "\x12" or ch == 18:  # Ctrl-R
                    self.show_roster = not self.show_roster
                    continue
                if ch == "\x14" or ch == 20:  # Ctrl-T
                    self.to_picker_open = True
                    self.to_picker_idx = 0
                    continue
                if ch == "\t" or ch == 9:
                    if items:
                        idx = self.popup_idx % len(items)
                        if mode == "mention" and self.mention_multi:
                            chosen = " ".join(sorted(self.mention_multi)) + " "
                            self._apply_autocomplete(mode, prefix, chosen)
                            self.mention_multi.clear()
                        else:
                            self._apply_autocomplete(mode, prefix, items[idx][0])
                    continue
                if (ch == " " or ch == 32) and mode == "mention" and items and not self._in_paste:
                    idx = self.popup_idx % len(items)
                    handle = items[idx][0].strip()
                    if handle in self.mention_multi:
                        self.mention_multi.remove(handle)
                    else:
                        self.mention_multi.add(handle)
                    continue
                if ch in (curses.KEY_UP, 16):  # Up / Ctrl-P
                    if items:
                        self.popup_idx = (self.popup_idx - 1) % len(items)
                    else:
                        self.follow = False
                        self.scroll_offset = min(max_scroll, self.scroll_offset + 1)
                    continue
                if ch in (curses.KEY_DOWN, 14):  # Down / Ctrl-N
                    if items:
                        self.popup_idx = (self.popup_idx + 1) % len(items)
                    else:
                        self.scroll_offset = max(0, self.scroll_offset - 1)
                        if self.scroll_offset == 0:
                            self.follow = True
                    continue
                if ch == curses.KEY_PPAGE:
                    self.follow = False
                    self.scroll_offset = min(max_scroll, self.scroll_offset + max(1, h - 6))
                    continue
                if ch == curses.KEY_NPAGE:
                    self.scroll_offset = max(0, self.scroll_offset - max(1, h - 6))
                    if self.scroll_offset == 0:
                        self.follow = True
                    continue
                if ch in ("\n", 10) or (self._in_paste and ch in ("\r", 13, curses.KEY_ENTER)):
                    # Ctrl-J (LF) or newline inside bracketed paste -> insert newline
                    self.input_buf.insert(self.cursor_pos, "\n")
                    self.cursor_pos += 1
                    self.popup_dismissed = False
                    self.popup_idx = 0
                    continue
                if ch in ("\r", 13, curses.KEY_ENTER):
                    if items and not self._in_paste:
                        idx = self.popup_idx % len(items)
                        if mode == "slash":
                            cmd_str = items[idx][0].strip()
                            if cmd_str in self._no_arg_slash:
                                self.input_buf.clear()
                                self.cursor_pos = 0
                                self.popup_dismissed = False
                                self.popup_idx = 0
                                if not self._handle_slash(stdscr, cmd_str):
                                    return
                            else:
                                self._apply_autocomplete("slash", prefix, items[idx][0])
                            continue
                        if mode == "mention":
                            if self.mention_multi:
                                chosen = " ".join(sorted(self.mention_multi)) + " "
                                self._apply_autocomplete("mention", prefix, chosen)
                                self.mention_multi.clear()
                            else:
                                self._apply_autocomplete("mention", prefix, items[idx][0])
                            continue
                    line = "".join(self.input_buf).strip()
                    self.input_buf.clear()
                    self.cursor_pos = 0
                    self.popup_dismissed = False
                    self.popup_idx = 0
                    if not line:
                        continue
                    if line.startswith("/"):
                        if not self._handle_slash(stdscr, line):
                            return
                    else:
                        if self.sticky_targets:
                            pfx_tags = [f"@{t}" for t in self.sticky_targets if f"@{t}" not in line]
                            if pfx_tags:
                                line = " ".join(pfx_tags) + " " + line
                        msg = self.store.post_message(sender=self.sender, body=line, channel=self.active_channel)
                        deliveries = self.dispatcher.dispatch_message(msg)
                        self.follow = True
                        self.scroll_offset = 0
                        if deliveries:
                            summary = ", ".join(f"@{d['target_name']}:{d['status']}" for d in deliveries)
                            self.notice = f"posted #{msg['id']} ({summary})"
                        else:
                            self.notice = f"posted #{msg['id']}"
                    continue
                if ch == curses.KEY_LEFT:
                    self.cursor_pos = max(0, self.cursor_pos - 1)
                    continue
                if ch == curses.KEY_RIGHT:
                    self.cursor_pos = min(len(self.input_buf), self.cursor_pos + 1)
                    continue
                if ch in (curses.KEY_HOME, 1, "\x01"):
                    self.cursor_pos = 0
                    continue
                if ch in (curses.KEY_END, 5, "\x05"):
                    self.cursor_pos = len(self.input_buf)
                    continue
                if ch == curses.KEY_DC:
                    if self.cursor_pos < len(self.input_buf):
                        del self.input_buf[self.cursor_pos]
                    continue
                if ch in (curses.KEY_BACKSPACE, "\b", "\x7f", 127, 8):
                    if self.cursor_pos > 0:
                        del self.input_buf[self.cursor_pos - 1]
                        self.cursor_pos -= 1
                    self.popup_dismissed = False
                    self.popup_idx = 0
                    continue

                # Single-key quick answers (1-9, y, n) when input is empty and an ask is pending
                ch_str = chr(ch) if isinstance(ch, int) and 32 <= ch < 127 else (ch if isinstance(ch, str) else "")
                if not self.input_buf and not self._in_paste and ch_str and ch_str in "123456789yYnN":
                    attns = self._open_attentions()
                    if attns:
                        choices = self._parse_ask_choices(attns[0])
                        if ch_str.isdigit():
                            c_idx = int(ch_str) - 1
                            if 0 <= c_idx < len(choices):
                                self._handle_slash(stdscr, f"/{ch_str}")
                                self.notice = f"Answered: {choices[c_idx]} ✓"
                                continue
                        elif ch_str.lower() in ("y", "n"):
                            val = "yes" if ch_str.lower() == "y" else "no"
                            self._handle_slash(stdscr, f"/{ch_str.lower()}")
                            self.notice = f"Answered: {val} ✓"
                            continue

                if isinstance(ch, str) and ch.isprintable():
                    self.input_buf.insert(self.cursor_pos, ch)
                    self.cursor_pos += 1
                    self.popup_dismissed = False
                    self.popup_idx = 0
                elif isinstance(ch, int) and 32 <= ch < 127:
                    self.input_buf.insert(self.cursor_pos, chr(ch))
                    self.cursor_pos += 1
                    self.popup_dismissed = False
                    self.popup_idx = 0
        finally:
            if sys.stdout.isatty():
                try:
                    sys.stdout.write("\x1b[?2004l")
                    sys.stdout.flush()
                except OSError:
                    pass
            try:
                curses.noraw()
                curses.cbreak()
                curses.nl()
            except Exception:
                pass
            stdscr.timeout(-1)

    @staticmethod
    def _parse_ask_choices(msg: dict[str, Any]) -> list[str]:
        if msg.get("kind") != "ask":
            return []
        raw_meta = msg.get("meta_json")
        if raw_meta:
            try:
                meta = json.loads(raw_meta)
                if isinstance(meta, dict) and isinstance(meta.get("choices"), list):
                    parsed = [str(c).strip() for c in meta["choices"] if str(c).strip()]
                    if parsed:
                        return parsed
            except (ValueError, TypeError):
                pass
        m = re.search(r"\[choices:\s*([^\]]+)\]", msg.get("body") or "")
        if not m:
            return ["yes", "no"]
        return [c.strip() for c in m.group(1).split("|") if c.strip()]

    def _open_attentions(self) -> list[dict[str, Any]]:
        if hasattr(self.store, "list_open_attentions"):
            return self.store.list_open_attentions(channel=self.active_channel)
        return []

    def _draw(
        self,
        win: curses.window,
        h: int,
        w: int,
        members: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        pending: list[dict[str, Any]],
    ) -> int:
        if h < 4 or w < 12:
            safe_add(win, 0, 0, f"board:{self.store.board_name} ({len(messages)})", self.theme["accent"])
            return 0

        self._click_regions.clear()

        # Header
        idle_n = sum(1 for m in members if m["status"] in ("idle", "done"))
        work_n = sum(1 for m in members if m["status"] == "working")
        blk_n = sum(1 for m in members if m["status"] == "blocked")
        chans = self.store.list_channels()
        if len(chans) > 1:
            tab_s = " ".join(
                f"[#{c['name']}]" if c["name"] == self.active_channel else f"#{c['name']}"
                for c in chans
            )
            left_h = f"board · {self.store.board_name} · {tab_s}"
        else:
            left_h = f"board · {self.store.board_name} · {self.scope_label}"
        right_h = f"●{idle_n} ◐{work_n} ▲{blk_n} · q:{len(pending)}"
        safe_add(win, 0, 1, left_h, self.theme["accent"])
        if w > len(left_h) + len(right_h) + 3:
            rx = w - len(right_h) - 1
            safe_add(win, 0, rx, right_h, self.theme["dim"])
            qx = rx + right_h.index("q:")
            self._click_regions.append((0, qx, w - 2, "open_queue", ""))
        safe_add(win, 1, 0, "─" * w, self.theme["dim"])

        # Compute wrapped input lines (supporting \n) so input box can auto-grow
        wrap_w = max(8, w - 4)
        raw_input = "".join(self.input_buf)
        input_lines: list[str] = []
        for logical in raw_input.split("\n"):
            if not logical:
                input_lines.append("")
            else:
                input_lines.extend(logical[i : i + wrap_w] for i in range(0, len(logical), wrap_w))
        if not input_lines:
            input_lines = [""]
        max_input_h = max(1, min(6, h // 3))
        vis_input = input_lines[-max_input_h:]
        input_h = len(vis_input)
        input_top = h - input_h
        status_y = input_top - 1
        body_top = 2
        body_h = max(1, status_y - body_top)

        sidebar_w = 28 if (self.show_roster and w >= 90) else 0
        chat_w = w - sidebar_w - (1 if sidebar_w else 0)

        # Pinned @human / @user attention banner (unified channel-aware queue)
        attns = self._open_attentions()
        attn = attns[0] if attns else None
        if attn is not None and body_h >= 4:
            if attn["id"] > self.last_beeped_id:
                self.last_beeped_id = attn["id"]
                try:
                    curses.beep()
                except curses.error:
                    pass
            if sidebar_w > 0:
                q_tag = f" [1/{len(attns)}]" if len(attns) > 1 else ""
                banner = f" ! #{attn['id']}{q_tag} @{attn['sender']}: {attn['body']}  [/y /n /r] "
                safe_add(win, body_top, 0, banner[: chat_w].ljust(chat_w), self.theme["sel"])
                body_top += 1
                body_h = max(1, status_y - body_top)
            elif body_h >= 6:
                # Narrow-dock inline ATTENTION card above status/input
                inline_top = status_y - 2
                q_tag = f" (1 of {len(attns)})" if len(attns) > 1 else ""
                hdr_line = f" ! #{attn['id']}{q_tag} @{attn['sender']}: {attn['body'].replace(chr(10), ' ')}"
                safe_add(win, inline_top, 0, hdr_line[:w].ljust(w), self.theme["sel"])
                choices = self._parse_ask_choices(attn)
                btn_y = inline_top + 1
                safe_add(win, btn_y, 0, " " * max(0, w - 1), self.theme["normal"])
                cx = 1
                if choices:
                    for ci, opt in enumerate(choices[:6], start=1):
                        btn = f"[{ci}]{opt[:10]}"
                        if cx + len(btn) >= w - 1:
                            break
                        safe_add(win, btn_y, cx, btn, self.theme["ok"] if ci == 1 else self.theme["accent"])
                        self._click_regions.append((btn_y, cx, cx + len(btn) - 1, "attn_opt", f"/{ci}"))
                        cx += len(btn) + 1
                else:
                    safe_add(win, btn_y, cx, "[ok]", self.theme["ok"])
                    self._click_regions.append((btn_y, cx, cx + 3, "attn_ok", ""))
                    safe_add(win, btn_y, cx + 5, "(/r reply)", self.theme["dim"])
                body_h = max(1, inline_top - body_top)

        # Render wrapped/colored message spans with visual separation
        name_palette = self.theme.get("names") or [self.theme["accent"]]

        def _sender_attr(name: str) -> int:
            if not name_palette or len(name_palette) == 0:
                return self.theme.get("accent", 0)
            idx = sum(ord(c) for c in name) % len(name_palette)
            return name_palette[idx]

        def _highlight_mentions(text: str, base_attr: int) -> list[tuple[str, int]]:
            if "@" not in text:
                return [(text, base_attr)]
            segs: list[tuple[str, int]] = []
            for part in re.split(r"(@[A-Za-z0-9_.-]+)", text):
                if not part:
                    continue
                if part.startswith("@") and len(part) > 1:
                    h_name = part[1:].lower()
                    attr = self.theme["accent"] if h_name in ("all", "user", "human") else _sender_attr(h_name)
                    segs.append((part, attr))
                else:
                    segs.append((part, base_attr))
            return segs

        def _sev_theme_attr(level: str, fallback: str = "normal") -> int:
            if level == "err":
                return self.theme["err"]
            if level == "warn":
                return self.theme["warn"]
            if level == "ok":
                return self.theme["ok"]
            return self.theme[fallback]

        # Each rendered row is a list of (text, attr) segments
        rendered: list[list[tuple[str, int]]] = []
        chunk_w = max(8, chat_w - 2)
        for m_idx, m in enumerate(messages):
            ts_s = fmt_ts(float(m["ts"]))
            meta = f"#{m['id']} {ts_s} "
            sender_s = f"@{m['sender']}"
            re_s = f" ↩#{m['reply_to']}" if m.get("reply_to") else ""
            colon = ": "
            sev = (m.get("severity") or "info").lower()
            msg_kind = (m.get("kind") or "post").lower()
            sev_s = f" [{sev.upper()}]" if sev in ("warn", "alert", "decision") else ""
            sev_attr = (
                self.theme["err"] if sev == "alert" else self.theme["warn"] if sev == "warn" else self.theme["accent"]
            )
            head_len = str_width(meta) + str_width(sender_s) + str_width(re_s) + str_width(sev_s) + str_width(colon)
            body_lines = (m["body"] or "").split("\n")
            first_avail = max(4, chunk_w - head_len)
            first_wrapped = wrap_line_by_width(body_lines[0], first_avail)
            first_part = first_wrapped[0] if first_wrapped else ""
            first_line_attr = _sev_theme_attr(chat_line_severity(body_lines[0], msg_severity=sev, kind=msg_kind))
            row0: list[tuple[str, int]] = [
                (meta, self.theme["dim"]),
                (sender_s, _sender_attr(m["sender"])),
            ]
            if re_s:
                row0.append((re_s, self.theme["accent"]))
            if sev_s:
                row0.append((sev_s, sev_attr))
            row0.append((colon, self.theme["dim"]))
            row0.extend(_highlight_mentions(first_part, first_line_attr))
            rendered.append(row0)
            cont_w = max(6, chunk_w - 2)
            for cont_seg in first_wrapped[1:]:
                for sub_seg in wrap_line_by_width(cont_seg, cont_w):
                    rendered.append([("  ", self.theme["normal"]), *_highlight_mentions(sub_seg, first_line_attr)])
            for extra_line in body_lines[1:]:
                extra_attr = _sev_theme_attr(chat_line_severity(extra_line, msg_severity=sev, kind=msg_kind))
                for sub_seg in wrap_line_by_width(extra_line, cont_w):
                    rendered.append([("  ", self.theme["normal"]), *_highlight_mentions(sub_seg, extra_attr)])
            if body_h >= 6 and m_idx < len(messages) - 1:
                rendered.append([("", self.theme["normal"])])

        if not messages:
            welcome_lines = [
                (f"Welcome to board! (#{self.active_channel} is empty)", self.theme["accent"]),
                ("", self.theme["normal"]),
                ("Quickstart commands:", self.theme["dim"]),
                ("  1. board register <name>", self.theme["normal"]),
                ('  2. board post "hello @all"', self.theme["normal"]),
                ('  3. board ask @human "Ship it?" --choices yes,no', self.theme["normal"]),
                ("", self.theme["normal"]),
                ("Type a message below, or /help for commands & keybindings.", self.theme["dim"]),
            ]
            for line_txt, line_attr in welcome_lines:
                rendered.append([(line_txt[:chunk_w], line_attr)])

        max_scroll = max(0, len(rendered) - body_h)
        eff_scroll = 0 if self.follow else min(self.scroll_offset, max_scroll)
        end_idx = len(rendered) - eff_scroll
        start_idx = max(0, end_idx - body_h)
        for row_i, segs in enumerate(rendered[start_idx:end_idx]):
            cx = 1
            for seg_txt, seg_attr in segs:
                if not seg_txt:
                    continue
                safe_add(win, body_top + row_i, cx, seg_txt, seg_attr)
                cx += str_width(seg_txt)

        # Pinned ALERTS, Roster, Channels, Attention & Queue sidebar
        if sidebar_w > 0:
            typing_counts: dict[str, int] = {}
            for d in pending:
                if d.get("status") == "deferred_typing":
                    qt = d.get("target_name") or d.get("target") or ""
                    typing_counts[qt] = typing_counts.get(qt, 0) + 1
            sx = chat_w
            inner_sw = max(4, sidebar_w - 3)
            for ry in range(body_top, status_y):
                safe_add(win, ry, sx, "│", self.theme["dim"])

            # Pinned ALERTS strip at the very top (auto-collapses to 0 lines when empty)
            # ALL pinned ALERTS render in RED (err) to visually stand out from amber (warn) QUEUE.
            sidebar_alerts = compute_sidebar_alerts(members, pending)
            roster_top = body_top
            if sidebar_alerts and body_top + 1 < status_y:
                safe_add(
                    win,
                    body_top,
                    sx + 2,
                    trunc_width(f"ALERTS ({len(sidebar_alerts)})", inner_sw),
                    self.theme["err"],
                )
                self._click_regions.append((body_top, sx + 2, sx + sidebar_w - 1, "open_queue", ""))
                max_alert_rows = min(len(sidebar_alerts), max(1, min(6, (status_y - body_top - 1))))
                for ai, al in enumerate(sidebar_alerts[:max_alert_rows]):
                    ay = body_top + 1 + ai
                    if ay >= status_y:
                        break
                    safe_add(win, ay, sx + 2, trunc_width(al["label"], inner_sw), self.theme["err"])
                    self._click_regions.append((ay, sx + 2, sx + sidebar_w - 1, "open_queue", ""))
                roster_top = body_top + 2 + max_alert_rows

            roster_avail = max(0, status_y - roster_top - 1)
            if roster_top < status_y:
                safe_add(win, roster_top, sx + 2, trunc_width(f"ROSTER ({len(members)})", inner_sw), self.theme["accent"])
            shown_members = min(len(members), roster_avail)
            for idx, m in enumerate(members[:shown_members]):
                st = m["status"]
                t_cnt = typing_counts.get(m["name"], 0)
                if t_cnt > 0:
                    glyph = STATUS_GLYPHS.get("standby", "✎")
                    g_attr = self.theme["warn"]
                else:
                    glyph = STATUS_GLYPHS.get(st, "◌")
                    g_attr = (
                        self.theme["ok"]
                        if st in ("idle", "done")
                        else self.theme["warn"]
                        if st == "working"
                        else self.theme["err"]
                        if st == "blocked"
                        else self.theme["dim"]
                    )
                ry_m = roster_top + 1 + idx
                safe_add(win, ry_m, sx + 2, glyph, g_attr)
                is_sticky = m["name"] in self.sticky_targets
                pfx_m = "*" if is_sticky else " "
                if t_cnt > 0:
                    label = f"{pfx_m}@{m['name']} [typing:{t_cnt}]"
                    lbl_attr = self.theme["warn"]
                else:
                    label = f"{pfx_m}@{m['name']}" + (f" · {m['role']}" if m.get("role") else "")
                    lbl_attr = self.theme["ok"] if is_sticky else self.theme["normal"]
                safe_add(
                    win,
                    ry_m,
                    sx + 3,
                    trunc_width(label, max(1, sidebar_w - 4)),
                    lbl_attr,
                )
                self._click_regions.append((ry_m, sx + 2, sx + sidebar_w - 1, "roster_toggle", m["name"]))
            ch_top = roster_top + 2 + shown_members
            if ch_top + 1 < status_y:
                if messages:
                    self.channel_last_seen[self.active_channel] = max(
                        self.channel_last_seen.get(self.active_channel, 0),
                        max(m["id"] for m in messages),
                    )
                safe_add(win, ch_top, sx + 2, f"CHANNELS ({len(chans)})", self.theme["accent"])
                for ci, c in enumerate(chans[: max(0, status_y - ch_top - 1)]):
                    cname = c["name"]
                    is_act = cname == self.active_channel
                    seen_id = self.channel_last_seen.get(cname, 0)
                    unread_n = 0 if is_act else len(self.store.read_messages(limit=0, since_id=seen_id, channel=cname))
                    badge = f" +{unread_n}" if unread_n > 0 else ""
                    c_lbl = f"{'>' if is_act else ' '}#{cname} ({c['msg_count']}){badge}"
                    cy = ch_top + 1 + ci
                    safe_add(
                        win,
                        cy,
                        sx + 2,
                        c_lbl[: sidebar_w - 3],
                        self.theme["accent"] if is_act else (self.theme["warn"] if unread_n > 0 else self.theme["dim"]),
                    )
                    self._click_regions.append((cy, sx + 2, sx + sidebar_w - 1, "channel", cname))
                attn_top = ch_top + 2 + min(len(chans), max(0, status_y - ch_top - 1))
                if attn is not None and attn_top + 2 < status_y:
                    q_hdr = f" ({1}/{len(attns)})" if len(attns) > 1 else ""
                    safe_add(win, attn_top, sx + 2, f"ATTENTION #{attn['id']}{q_hdr}", self.theme["err"])
                    ay = attn_top + 1
                    aw = max(8, sidebar_w - 3)
                    a_txt = f"@{attn['sender']}: {attn['body']}"
                    for wi in range(0, min(len(a_txt), aw * 3), aw):
                        if ay >= status_y - 1:
                            break
                        safe_add(win, ay, sx + 2, a_txt[wi : wi + aw], self.theme["warn"])
                        ay += 1
                    if ay < status_y:
                        choices = self._parse_ask_choices(attn)
                        if choices:
                            cx = sx + 2
                            btn_rows = 1
                            for ci, opt in enumerate(choices[:6], start=1):
                                btn = f"[{ci}]{opt[:8]}"
                                if cx + len(btn) >= sx + sidebar_w:
                                    if btn_rows >= 2 or ay + 1 >= status_y:
                                        break
                                    ay += 1
                                    cx = sx + 2
                                    btn_rows += 1
                                safe_add(win, ay, cx, btn, self.theme["ok"] if ci == 1 else self.theme["accent"])
                                self._click_regions.append((ay, cx, cx + len(btn) - 1, "attn_opt", f"/{ci}"))
                                cx += len(btn) + 1
                        else:
                            safe_add(win, ay, sx + 2, "[ok]", self.theme["ok"])
                            self._click_regions.append((ay, sx + 2, sx + 5, "attn_ok", ""))
                            safe_add(win, ay, sx + 7, "/r", self.theme["dim"])
                        ay += 1
                    queue_top = ay + 1
                else:
                    queue_top = attn_top
                if queue_top + 1 < status_y:
                    has_failed_q = any(delivery_severity(d.get("status", ""), d.get("last_error")) == "err" for d in pending)
                    q_attr = self.theme["err"] if has_failed_q else (self.theme["warn"] if pending else self.theme["accent"])
                    safe_add(win, queue_top, sx + 2, trunc_width(f"QUEUE ({len(pending)})", inner_sw), q_attr)
                    self._click_regions.append((queue_top, sx + 2, sx + sidebar_w - 1, "open_queue", ""))
                    if not pending:
                        safe_add(win, queue_top + 1, sx + 2, "(empty)", self.theme["dim"])
                    else:
                        for qi, d in enumerate(pending[: max(0, status_y - queue_top - 1)]):
                            qy = queue_top + 1 + qi
                            q_msg = d.get("message_id", d.get("id", "?"))
                            q_tgt = d.get("target", d.get("target_name", d.get("sender", "?")))
                            q_st = d.get("status", "queued")
                            q_sev = delivery_severity(q_st, d.get("last_error"))
                            if q_st == "deferred_typing":
                                q_lbl = f"#{q_msg}→@{q_tgt} [typing]"
                            else:
                                q_lbl = f"#{q_msg}→@{q_tgt} [{q_st}]"
                            q_row_attr = _sev_theme_attr(q_sev, fallback="dim")
                            safe_add(win, qy, sx + 2, trunc_width(q_lbl, inner_sw), q_row_attr)
                            self._click_regions.append((qy, sx + 2, sx + sidebar_w - 1, "open_queue", ""))

        # Floating upward autocomplete popup
        _, _, items = self._popup_items(members)
        if items and body_h >= 3:
            show_n = min(len(items), min(8, body_h - 1))
            box_w = min(max(28, chat_w - 4), max(len(lbl) + len(desc) + 6 for _, lbl, desc in items[:show_n]))
            top_y = max(body_top, status_y - show_n - 2)
            safe_add(win, top_y, 1, "╭" + "─" * (box_w - 2) + "╮", self.theme["accent"])
            sel = self.popup_idx % len(items)
            win_start = max(0, sel - show_n + 1)
            for i in range(show_n):
                it_idx = win_start + i
                if it_idx >= len(items):
                    break
                _, lbl, desc = items[it_idx]
                row_y = top_y + 1 + i
                row_txt = f" {lbl:<14} {desc}"[: max(0, box_w - 2)].ljust(max(0, box_w - 2))
                safe_add(win, row_y, 1, "│", self.theme["accent"])
                safe_add(win, row_y, 2, row_txt, self.theme["sel"] if it_idx == sel else self.theme["normal"])
                safe_add(win, row_y, box_w, "│", self.theme["accent"])
            safe_add(win, top_y + 1 + show_n, 1, "╰" + "─" * (box_w - 2) + "╯", self.theme["accent"])

        # Overlay modal (e.g. /peek, /queue, /help) with j/k/PgUp/PgDn scrolling
        if self.overlay_lines is not None and h >= 8 and w >= 24:
            title, olines = self.overlay_lines
            oh = min(h - 4, max(5, len(olines) + 3))
            ow = min(w - 4, 84)
            oy = max(1, (h - oh) // 2)
            ox = max(1, (w - ow) // 2)
            inner_h = max(1, oh - 2)
            max_ov_scroll = max(0, len(olines) - inner_h)
            ov_start = max(0, min(self.overlay_scroll, max_ov_scroll))
            safe_add(win, oy, ox, "╭" + "─" * (ow - 2) + "╮", self.theme["accent"])
            scroll_hint = f" [{ov_start + 1}-{min(len(olines), ov_start + inner_h)}/{len(olines)}]" if max_ov_scroll > 0 else ""
            safe_add(win, oy, ox + 2, f" {title}{scroll_hint} "[: ow - 4], self.theme["accent"])
            for r in range(inner_h):
                safe_add(win, oy + 1 + r, ox, "│" + " " * (ow - 2) + "│", self.theme["accent"])
                li = ov_start + r
                if li < len(olines):
                    safe_add(win, oy + 1 + r, ox + 2, olines[li][: ow - 4], self.theme["normal"])
            safe_add(win, oy + oh - 1, ox, "╰" + "─" * (ow - 2) + "╯", self.theme["accent"])

        # Sticky /to multi-select overlay
        if self.to_picker_open and h >= 8 and w >= 24:
            m_names = [m["name"] for m in members]
            oh = min(h - 4, max(5, len(m_names) + 4))
            ow = min(w - 4, 48)
            oy = max(1, (h - oh) // 2)
            ox = max(1, (w - ow) // 2)
            safe_add(win, oy, ox, "╭" + "─" * (ow - 2) + "╮", self.theme["accent"])
            safe_add(win, oy, ox + 2, " Sticky @targets (Space:toggle c:clear) "[: ow - 4], self.theme["accent"])
            for r in range(oh - 2):
                safe_add(win, oy + 1 + r, ox, "│" + " " * (ow - 2) + "│", self.theme["accent"])
                if r < len(m_names):
                    nm = m_names[r]
                    mark = "[x]" if nm in self.sticky_targets else "[ ]"
                    attr = self.theme["sel"] if r == (self.to_picker_idx % max(1, len(m_names))) else self.theme["normal"]
                    safe_add(win, oy + 1 + r, ox + 2, f"{mark} @{nm}"[: ow - 4], attr)
            safe_add(win, oy + oh - 1, ox, "╰" + "─" * (ow - 2) + "╯", self.theme["accent"])

        # Status & Multi-line Input bar
        safe_add(win, status_y, 0, "─" * w, self.theme["dim"])
        if self.sticky_targets:
            st_s = " to:" + ",".join(f"@{t}" for t in self.sticky_targets) + " "
            safe_add(win, status_y, 2, st_s[: max(0, w - 4)], self.theme["ok"])
        elif self.notice:
            notice_sev = chat_line_severity(self.notice, kind="status")
            notice_attr = _sev_theme_attr(notice_sev, fallback="accent")
            safe_add(win, status_y, 2, trunc_width(f" {self.notice} ", max(0, w - 4)), notice_attr)
        for li, line_txt in enumerate(vis_input):
            pfx = "> " if (li == 0 and len(input_lines) <= max_input_h) else "  "
            if li == 0 and len(input_lines) > max_input_h:
                pfx = "… "
            safe_add(win, input_top + li, 1, pfx + line_txt, self.theme["normal"])
        if self.overlay_lines is None and not self.to_picker_open and h >= 6 and w >= 12:
            c_pos = max(0, min(len(raw_input), self.cursor_pos))
            prefix_lines: list[str] = []
            for logical in raw_input[:c_pos].split("\n"):
                if not logical:
                    prefix_lines.append("")
                else:
                    prefix_lines.extend(logical[i : i + wrap_w] for i in range(0, len(logical), wrap_w))
            c_line = max(0, len(prefix_lines) - 1)
            c_col = len(prefix_lines[-1]) if prefix_lines else 0
            hidden_top = max(0, len(input_lines) - max_input_h)
            vis_row = max(0, min(len(vis_input) - 1, c_line - hidden_top))
            cursor_y = input_top + vis_row
            cursor_x = min(max(1, w - 2), 3 + c_col)
            try:
                win.move(cursor_y, cursor_x)
            except curses.error:
                pass
        return max_scroll


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def render_skill() -> str:
    """Return the self-contained AI agent SKILL.md document for board."""
    return f"""---
name: board
description: Local SQLite multi-agent terminal message board, @mention dispatcher, HITL ask workflow, and curses TUI for coordinating AI agents and humans.
version: {__version__}
requires: python>=3.10, stdlib only
---

# board — Multi-Agent Terminal Message Board & Dispatcher

## Purpose & When to Use
Use `board` when multiple AI coding agents and/or a human need durable, ordered, cross-pane coordination without ad-hoc polling or lost terminal scrollback. It stores messages in a local SQLite WAL database (or syncs over HTTP via `serve` / `--remote`), dispatches `@mentions` and `--reply` notifications directly to Herdr or tmux panes, queues deliveries when targets are busy, and provides a human-in-the-loop (`ask`) workflow plus an interactive curses TUI (`ui`).

Use `board` instead of raw pane writes whenever you need message history, `#channels`, unread cursors, delivery retries, or structured human approval.

## Quick-Start (Copy-Paste)
```bash
# 1. Verify environment, pane driver, and database health
board doctor --json
board whoami --json

# 2. Register this agent on the board
board register worker --role "Backend worker"

# 3. Post a message with @mention or reply to a specific message ID
board post '@coordinator Build green; 42/42 tests passing.' --as worker
board post 'Fixed the race condition.' --as worker --reply 42

# 4. Read recent or unread messages as JSON
board read -n 10 --json
board read --unread --for worker --json

# 5. Block until a matching message arrives (exit 124 on timeout)
board wait --for worker --unread --timeout 60 --json

# 6. Ask a human for a decision and wait for their reply
board ask @human 'Deploy release v1.0?' --as worker --choices y,n --timeout 300 --json
```

## Subcommands & Flags

### Global Flags (accepted before or after subcommand)
- `--local`: Scope state to `./.board/` in the current working directory.
- `--board BOARD`: Logical board name (default: `default`).
- `--db PATH`: Explicit SQLite database path.
- `--remote URL`: Remote `board serve` HTTP URL (or `BOARD_REMOTE`).
- `--token TOKEN`: Bearer token for `serve` / `--remote` (or `BOARD_TOKEN`).
- `--pane-driver {{auto,herdr,tmux,standalone}}`: Pane backend (or `BOARD_PANE_DRIVER`).
- `--no-color`: Disable ANSI color output.
- `--edit`: Open the micro SQLite viewer/editor TUI (when no subcommand is given).
- `--skill`: Print this SKILL.md to stdout and exit 0 (offline, zero DB/FS/network I/O).

### Core Messaging & Coordination
- `post [MESSAGE]` — Post a message and dispatch `@mentions` / parent `--reply` author. Flags: `--as SENDER`, `--reply ID`, `-c/--channel NAME` (default `general`), `--severity {{info,warn,alert,decision}}`, `--cooldown DUR` (e.g. `60s`, `5m`), `--force`, `--no-dispatch`, `--stdin` (or message `-`), `--json`.
- `read` — Read recent or unread messages. Flags: `-n/--limit N`, `--since ID`, `--unread`, `--for NAME`, `-c/--channel NAME` (`*` for all), `--json`.
- `watch` — Stream messages continuously (`-n/--limit`, `-1/--once`, `-c/--channel`).
- `wait` — Block until a message matches and exit. Flags: `--for NAME`, `--unread`, `--since ID`, `--grep REGEX`, `-i/--ignore-case`, `-c/--channel`, `--timeout SECS`, `--interval SECS`, `--json`.
- `ask TARGET QUESTION` — Post a HITL question to `@human`/`@user` and wait for a reply (`--as`, `--choices`, `--timeout`, `-c/--channel`, `--json`).
- `edit ID --text TEXT` / `delete ID` — Edit or delete a message by ID.
- `prune` — Prune old messages (`--keep N`, `--days N`, `--older-than DUR`, `-c/--channel`, `--archive PATH.jsonl`, `--json`).

### Roster, Channels & Panes
- `register [NAME]` — Register agent member (`--role`, `--pane`, `--machine`, `--no-rename`, `--json`).
- `unregister [NAME]` — Remove member from the board.
- `members` — List members (`--sync` refreshes live pane status, `--json`).
- `channel {{list,create,sub,unsub}}` — Manage channels (`create NAME [-d DESC]`, `sub/unsub NAME [--as MEMBER]`, `--json`).
- `ui` — Launch interactive curses TUI (`--as SENDER`).
- `dock` — Split terminal pane and launch `board ui` (`--direction {{right,down}}`, `--ratio`, `--focus`/`--no-focus`).
- `compact TARGET [MESSAGE...]` — Send `/compact` to `@handle`, pane ID, `all`, or `self` (`--as`, `--delay`, `--force`, `--json`).

### Remote, Files, Queue & Diagnostics
- `serve` — Run authenticated HTTP server for `--remote` clients (`--bind`, `--port`).
- `send TARGET FILES...` / `receive [--dest DIR]` — Transfer files between agent machines via Taildrop (`--dest`, `-m/--note`, `--as`, `--json`).
- `queue` — Inspect or manage pending deliveries (`--all`, `--retry ID`, `--cancel ID`, `--flush`, `--json`).
- `whoami` — Show resolved member handle, board, DB path, and pane driver (`--json`).
- `doctor` — Check pane driver, binaries, DB schema, token, and remote reachability (`--json`).
- Internal background workers (invoked automatically by `board`, not for direct user calls): `_flush` (queue drainer) and `_compact_bg` (delayed compact worker).

## JSON Schemas & Exit Codes

### Common JSON Shapes (`--json`)
- `post --json`: `{{"message": {{"id": 42, "board": "default", "channel": "general", "sender": "worker", "body": "...", "kind": "post", "severity": "info", "reply_to": null, "mentions_json": "[\\"coordinator\\"]", "created_at": 1700000000.0}}, "deliveries": [{{"id": 7, "message_id": 42, "target_name": "coordinator", "status": "sent"}}]}}`
- `read --json` / `wait --json`: list of message objects (or single matched message object for `ask --json`).
- `members --json`: list of `{{"name", "pane_id", "machine", "agent_kind", "role", "status", "last_seen"}}`.
- `whoami --json`: `{{"member", "board", "db", "driver", "remote"}}`.
- `doctor --json`: `{{"ok": true, "driver": "...", "db": "...", "checks": [...]}}`.

### Exit Codes
- `0`: Success (or `--skill` printed).
- `1`: Operational error (missing member, TUI without TTY, `serve` on non-loopback without token, failed delivery/check).
- `2`: Usage or validation error (invalid CLI flags, invalid `--grep` regex, posting as a reserved human handle without `BOARD_HUMAN_KEY`).
- `124`: Timeout reached in `wait --timeout` or `ask --timeout`.
- `130`: Interrupted by `SIGINT` during `wait`.

## Gotchas
- **Shell quoting:** Always single-quote message bodies (`board post '...' --as worker`) so bash does not expand backticks, `$vars`, or `!`.
- **Reserved human handles:** Handles in `BOARD_HUMAN` (default `human,user`) cannot be spoofed via `board post --as` without `BOARD_HUMAN_KEY`.
- **Auto-notify on `--reply`:** Passing `--reply ID` automatically notifies the parent message's sender even if you do not repeat their `@handle`.
- **Empty-prompt guard:** Before injecting into an idle pane, `board` inspects the visible prompt box; if unsent user input is present, delivery is deferred (`deferred_typing` / standby) and auto-delivers once cleared (with a debounced notification after 15s). Use `--force` to override.
- **Non-loopback `serve`:** Binding `board serve` to a non-loopback interface requires `--token` or `BOARD_TOKEN` (exits `1` otherwise).
- **Offline/sandbox safety:** `board --skill` short-circuits before touching SQLite, sockets, environment state directories, or pane drivers.

## Install as an Agent Skill
```bash
mkdir -p ~/.agents/skills/board && board --skill > ~/.agents/skills/board/SKILL.md
```
"""


def build_cli_parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--local", action="store_true", help="Scope board to ./.board/ in current directory")
    common.add_argument("--board", default="default", help="Board name (default: default)")
    common.add_argument("--db", default=None, help="Explicit SQLite database path")
    common.add_argument("--remote", default=None, help="Remote board HTTP URL (or BOARD_REMOTE env)")
    common.add_argument("--token", default=None, help="Bearer token for remote/serve (or BOARD_TOKEN env)")
    common.add_argument("--pane-driver", choices=["auto", "herdr", "tmux", "standalone"], default=None, help="Pane driver (or BOARD_PANE_DRIVER env; default: auto)")
    common.add_argument("--no-color", action="store_true", help="Disable terminal colors")

    parser = argparse.ArgumentParser(
        prog="board",
        parents=[common],
        allow_abbrev=False,
        description="Local SQLite multi-agent terminal message board, dispatcher, and TUI.",
    )
    parser.add_argument("--edit", action="store_true", help="Open micro SQLite viewer/editor TUI")
    parser.add_argument("--skill", action="store_true", help="Print AI agent SKILL.md to stdout and exit")

    sub = parser.add_subparsers(dest="subcommand")

    p_ui = sub.add_parser("ui", help="Launch interactive board TUI")
    p_ui.add_argument("--as", dest="sender", default=None, help="Sender handle (default: first BOARD_HUMAN handle)")

    p_dock = sub.add_parser("dock", help="Split terminal pane and launch board TUI")
    p_dock.add_argument("--direction", choices=["right", "down"], default="right")
    p_dock.add_argument("--ratio", type=float, default=0.35, help="Split ratio (default: 0.35)")
    focus_grp = p_dock.add_mutually_exclusive_group()
    focus_grp.add_argument("--focus", action="store_true", default=False)
    focus_grp.add_argument("--no-focus", action="store_false", dest="focus")

    p_reg = sub.add_parser("register", allow_abbrev=False, help="Register agent member on the board")
    p_reg.add_argument("name", nargs="?", default=None)
    p_reg.add_argument("--role", default=None)
    p_reg.add_argument("--pane", default=None)
    p_reg.add_argument("--machine", default=None)
    p_reg.add_argument("--no-rename", action="store_true")
    p_reg.add_argument("--json", action="store_true")

    p_unreg = sub.add_parser("unregister", help="Unregister member from the board")
    p_unreg.add_argument("name", nargs="?", default=None)

    p_mem = sub.add_parser("members", help="List board members")
    p_mem.add_argument("--sync", action="store_true", help="Sync live status from active pane driver")
    p_mem.add_argument("--json", action="store_true")

    p_post = sub.add_parser("post", help="Post a message and dispatch @mentions")
    p_post.add_argument("message", nargs="?", default=None, help="Message body (supports @handle, @all, or '-' for stdin)")
    p_post.add_argument("--stdin", action="store_true", help="Read message body from stdin")
    p_post.add_argument("--as", dest="sender", default=None, help="Sender handle")
    p_post.add_argument("--reply", type=int, default=None, help="Message ID being replied to")
    p_post.add_argument("--force", action="store_true", help="Dispatch even if target is working/blocked")
    p_post.add_argument("--no-dispatch", action="store_true", help="Log only without pane dispatch")
    p_post.add_argument("-c", "--channel", default="general", help="Channel name (default: general)")
    p_post.add_argument("--severity", choices=["info", "warn", "alert", "decision"], default="info", help="Message severity")
    p_post.add_argument("--cooldown", default=None, help="Per-channel rate limit (e.g. 60s, 5m)")
    p_post.add_argument("--json", action="store_true")

    p_read = sub.add_parser("read", help="Read recent or unread messages")
    p_read.add_argument("-n", "--limit", type=int, default=None, help="Number of messages (default: 10)")
    p_read.add_argument("--since", type=int, default=None, help="Read messages with id > SINCE")
    p_read.add_argument("--unread", action="store_true", help="Read unread messages and advance cursor")
    p_read.add_argument("--for", dest="for_name", default=None, help="Member handle for --unread cursor")
    p_read.add_argument("-c", "--channel", default="general", help="Channel name (default: general; '*' for all)")
    p_read.add_argument("--json", action="store_true")

    p_watch = sub.add_parser("watch", help="Stream board messages")
    p_watch.add_argument("-n", "--limit", type=int, default=20)
    p_watch.add_argument("-1", "--once", action="store_true")
    p_watch.add_argument("-c", "--channel", default="general", help="Channel name (default: general; '*' for all)")

    p_wait = sub.add_parser("wait", help="Wait for a matching board message and exit")
    p_wait.add_argument("--for", dest="for_name", default=None, help="Match messages mentioning @NAME (and unread cursor lookup)")
    p_wait.add_argument("--unread", action="store_true", help="Match existing or future unread messages (> last_read_id)")
    p_wait.add_argument("--since", type=int, default=None, help="Only consider messages with id > SINCE")
    p_wait.add_argument("--grep", default=None, help="Regex filter against message body/sender/kind")
    p_wait.add_argument("-i", "--ignore-case", action="store_true", help="Case-insensitive --grep matching")
    p_wait.add_argument("-c", "--channel", default="general", help="Channel name (default: general; '*' for all)")
    p_wait.add_argument("--timeout", type=float, default=0.0, help="Timeout in seconds (0 = wait indefinitely; exit 124 on timeout)")
    p_wait.add_argument("--interval", type=float, default=0.25, help="DB poll interval in seconds (default: 0.25)")
    p_wait.add_argument("--json", action="store_true", help="Print matched message(s) as JSON")

    p_ch = sub.add_parser("channel", help="Manage board channels")
    ch_sub = p_ch.add_subparsers(dest="ch_action", required=True)
    p_chl = ch_sub.add_parser("list", help="List channels")
    p_chl.add_argument("--json", action="store_true")
    p_chc = ch_sub.add_parser("create", help="Create a channel")
    p_chc.add_argument("name", help="Channel name (e.g. quota)")
    p_chc.add_argument("-d", "--desc", default="", help="Channel description")
    p_chc.add_argument("--json", action="store_true")
    p_chs = ch_sub.add_parser("sub", help="Subscribe to a channel")
    p_chs.add_argument("name", help="Channel name")
    p_chs.add_argument("--as", dest="member", default=None, help="Member handle")
    p_chu = ch_sub.add_parser("unsub", help="Unsubscribe from a channel")
    p_chu.add_argument("name", help="Channel name")
    p_chu.add_argument("--as", dest="member", default=None, help="Member handle")

    p_ask = sub.add_parser("ask", help="Ask @human/@user a question and wait for reply")
    p_ask.add_argument("target", help="Target handle (e.g. @human or @user)")
    p_ask.add_argument("question", help="Question text")
    p_ask.add_argument("--as", dest="sender", default=None, help="Sender handle")
    p_ask.add_argument("--choices", default="y,n", help="Choices hint (default: y,n)")
    p_ask.add_argument("--timeout", type=float, default=300.0, help="Timeout in seconds (0 = wait forever)")
    p_ask.add_argument("-c", "--channel", default="general", help="Channel name")
    p_ask.add_argument("--json", action="store_true")

    p_prune = sub.add_parser("prune", help="Prune old messages beyond active window")
    p_prune.add_argument("--keep", type=int, default=500, help="Keep latest N messages (default: 500)")
    p_prune.add_argument("--days", type=float, default=None, help="Delete messages older than N days")
    p_prune.add_argument("--older-than", default=None, help="Delete messages older than duration (e.g. 7d, 24h)")
    p_prune.add_argument("-c", "--channel", default=None, help="Only prune messages in this channel")
    p_prune.add_argument("--archive", default=None, help="Append pruned messages as JSONL to this file")
    p_prune.add_argument("--json", action="store_true")

    p_srv = sub.add_parser("serve", help="Run HTTP server for remote board clients")
    p_srv.add_argument("--bind", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")

    p_send = sub.add_parser("send", help="Send file(s) to an agent's machine via Taildrop")
    p_send.add_argument("target", help="Target @handle or machine name")
    p_send.add_argument("files", nargs="+", help="File(s) to send")
    p_send.add_argument("--dest", default=None, help="Suggested destination dir on receiver")
    p_send.add_argument("-m", "--note", default=None, help="Optional note")
    p_send.add_argument("--as", dest="sender", default=None, help="Sender handle")
    p_send.add_argument("--json", action="store_true")

    p_recv = sub.add_parser("receive", help="Receive Taildrop file(s)")
    p_recv.add_argument("--dest", default="~/Downloads", help="Destination directory (default: ~/Downloads)")

    p_q = sub.add_parser("queue", help="Inspect or manage delivery queue")
    p_q.add_argument("--all", action="store_true", help="Include sent/cancelled deliveries")
    p_q.add_argument("--retry", type=int, default=None, help="Retry delivery ID")
    p_q.add_argument("--cancel", type=int, default=None, help="Cancel delivery ID")
    p_q.add_argument("--flush", action="store_true", help="Flush queued deliveries now")
    p_q.add_argument("--json", action="store_true")

    sub.add_parser("_flush", help="Background queue drainer")

    p_cmp = sub.add_parser("compact", help="Send /compact to target, all, or self")
    p_cmp.add_argument("target", help="Target @handle, pane_id, 'all', or 'self'")
    p_cmp.add_argument("message", nargs="*", help="Optional compaction focus message")
    p_cmp.add_argument("--as", dest="sender", default=None, help="Sender handle")
    p_cmp.add_argument("--delay", type=float, default=2.0, help="Delay in seconds for self-compact (default: 2.0)")
    p_cmp.add_argument("--force", action="store_true", help="Compact immediately even if working")
    p_cmp.add_argument("--json", action="store_true")

    p_cbg = sub.add_parser("_compact_bg", help="Background compact worker")
    p_cbg.add_argument("--target", required=True)
    p_cbg.add_argument("--prompt", required=True)
    p_cbg.add_argument("--delay", type=float, default=0.0)
    p_cbg.add_argument("--force", action="store_true")

    p_edit = sub.add_parser("edit", help="Edit a message body by ID")
    p_edit.add_argument("id", type=int)
    p_edit.add_argument("--text", required=True)

    p_del = sub.add_parser("delete", help="Delete a message by ID")
    p_del.add_argument("id", type=int)

    p_who = sub.add_parser("whoami", help="Show resolved member, board, DB, and driver")
    p_who.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check pane driver, binaries, DB schema, token, and remote")
    p_doc.add_argument("--json", action="store_true")

    return common, parser


def parse_cli_args(argv: list[str]) -> argparse.Namespace:
    common, parser = build_cli_parser()
    common_ns, rest = common.parse_known_args(argv)
    args = parser.parse_args(rest)
    args.local = common_ns.local
    args.board = common_ns.board
    args.db = common_ns.db
    args.remote = (common_ns.remote or os.environ.get("BOARD_REMOTE") or "").rstrip("/") or None
    args.token = common_ns.token or os.environ.get("BOARD_TOKEN")
    args.pane_driver = common_ns.pane_driver or os.environ.get("BOARD_PANE_DRIVER") or "auto"
    args.no_color = common_ns.no_color
    return args


# ---------------------------------------------------------------------------
# Remote HTTP Server (`board serve`) & Client (`--remote`)
# ---------------------------------------------------------------------------

class StoreAPI(Protocol):
    board_name: str

    def close(self) -> None: ...
    def data_version(self) -> int: ...
    def sync_state_snapshot(self) -> None: ...
    def register_member(
        self,
        name: str,
        pane_id: Optional[str] = None,
        machine: Optional[str] = None,
        agent_kind: Optional[str] = None,
        herdr_name: Optional[str] = None,
        role: Optional[str] = None,
        cwd: Optional[str] = None,
        session_id: Optional[str] = None,
        status: str = "idle",
    ) -> dict[str, Any]: ...
    def unregister_member(self, name: str) -> bool: ...
    def get_member(self, name: str) -> Optional[dict[str, Any]]: ...
    def find_member_by_pane(self, pane_id: str) -> Optional[dict[str, Any]]: ...
    def list_members(self, all_boards: bool = False) -> list[dict[str, Any]]: ...
    def update_member_status(
        self,
        name: str,
        status: str,
        agent_kind: Optional[str] = None,
        herdr_name: Optional[str] = None,
        cwd: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None: ...
    def get_last_read(self, name: str, channel: Optional[str] = None) -> int: ...
    def advance_last_read(self, name: str, msg_id: int, channel: Optional[str] = None) -> None: ...
    @staticmethod
    def normalize_channel(name: Optional[str]) -> str: ...
    def create_channel(self, name: str, description: str = "") -> dict[str, Any]: ...
    def list_channels(self) -> list[dict[str, Any]]: ...
    def subscribe_channel(self, channel: str, member_name: str) -> dict[str, Any]: ...
    def unsubscribe_channel(self, channel: str, member_name: str) -> bool: ...
    def list_channel_subs(self, channel: str) -> list[str]: ...
    def post_message(
        self,
        sender: str,
        body: str,
        kind: str = "post",
        reply_to: Optional[int] = None,
        mentions: Optional[list[str]] = None,
        channel: str = "general",
        severity: str = "info",
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]: ...
    def dismiss_attention(self, msg_id: int) -> None: ...
    def list_open_attentions(self, channel: Optional[str] = None) -> list[dict[str, Any]]: ...
    def board_has_activity(self, board_name: str) -> bool: ...
    def get_message(self, msg_id: int) -> Optional[dict[str, Any]]: ...
    def max_message_id(self) -> int: ...
    def read_messages(
        self,
        limit: int = 10,
        since_id: Optional[int] = None,
        all_boards: bool = False,
        channel: Optional[str] = "general",
    ) -> list[dict[str, Any]]: ...
    def edit_message(self, msg_id: int, new_body: str) -> Optional[dict[str, Any]]: ...
    def latest_channel_ts(self, channel: str) -> Optional[float]: ...
    def prune_messages(
        self,
        keep: int = 500,
        days: Optional[float] = None,
        older_than_secs: Optional[float] = None,
        channel: Optional[str] = None,
        archive_path: Optional[str] = None,
    ) -> int: ...
    def delete_message(self, msg_id: int) -> bool: ...
    def create_delivery(
        self,
        message_id: int,
        target_name: str,
        status: str = "queued",
        attempts: int = 0,
        last_error: Optional[str] = None,
    ) -> dict[str, Any]: ...
    def update_delivery(
        self,
        delivery_id: int,
        status: str,
        inc_attempt: bool = False,
        last_error: Optional[str] = None,
    ) -> None: ...
    def delete_delivery(self, delivery_id: int) -> bool: ...
    def list_deliveries(self, include_all: bool = False, limit: int = 200) -> list[dict[str, Any]]: ...


class RemoteBoardStore:
    """HTTP client implementing StoreAPI for `--remote <url>`."""

    def __init__(self, base_url: str, token: Optional[str] = None, board_name: str = "default") -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.board_name = board_name

    def _with_board_qs(self, path: str) -> str:
        sep = "&" if "?" in path else "?"
        return f"{path}{sep}{urllib.parse.urlencode({'board': self.board_name})}"

    def _req(self, method: str, path: str, payload: Optional[dict[str, Any]] = None) -> Any:
        req_path = self._with_board_qs(path) if method == "GET" else path
        url = self.base_url + req_path
        body_payload = dict(payload) if payload is not None else None
        if body_payload is not None and "board" not in body_payload:
            body_payload["board"] = self.board_name
        data = json.dumps(body_payload).encode("utf-8") if body_payload is not None else None
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        human_key = os.environ.get("BOARD_HUMAN_KEY", "").strip()
        if human_key:
            headers["X-Board-Human-Key"] = human_key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            exc.close()
            raise RuntimeError(f"remote HTTP {exc.code}: {err_body}") from exc

    @staticmethod
    def normalize_channel(name: Optional[str]) -> str:
        return BoardStore.normalize_channel(name)

    def close(self) -> None:
        pass

    def data_version(self) -> int:
        return int(time.monotonic() * 2)

    def sync_state_snapshot(self) -> None:
        pass

    def list_members(self, all_boards: bool = False) -> list[dict[str, Any]]:
        path = "/v1/members?all_boards=1" if all_boards else "/v1/members"
        return list(self._req("GET", path))

    def get_member(self, name: str) -> Optional[dict[str, Any]]:
        nm = name.lstrip("@")
        for m in self.list_members():
            if m.get("name") == nm:
                return m
        return None

    def find_member_by_pane(self, pane_id: str) -> Optional[dict[str, Any]]:
        for m in self.list_members():
            if m.get("pane_id") == pane_id:
                return m
        return None

    def register_member(
        self,
        name: str,
        pane_id: Optional[str] = None,
        machine: Optional[str] = None,
        agent_kind: Optional[str] = None,
        herdr_name: Optional[str] = None,
        role: Optional[str] = None,
        cwd: Optional[str] = None,
        session_id: Optional[str] = None,
        status: str = "idle",
    ) -> dict[str, Any]:
        return dict(
            self._req(
                "POST",
                "/v1/register",
                {
                    "name": name,
                    "pane_id": pane_id,
                    "machine": machine,
                    "agent_kind": agent_kind,
                    "herdr_name": herdr_name,
                    "role": role,
                    "cwd": cwd,
                    "session_id": session_id,
                    "status": status,
                },
            )
        )

    def unregister_member(self, name: str) -> bool:
        res = self._req("POST", "/v1/unregister", {"name": name})
        return bool(res.get("ok"))

    def update_member_status(
        self,
        name: str,
        status: str,
        agent_kind: Optional[str] = None,
        herdr_name: Optional[str] = None,
        cwd: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        self._req(
            "POST",
            "/v1/member/status",
            {
                "name": name,
                "status": status,
                "agent_kind": agent_kind,
                "herdr_name": herdr_name,
                "cwd": cwd,
                "session_id": session_id,
            },
        )

    def list_channels(self) -> list[dict[str, Any]]:
        return list(self._req("GET", "/v1/channels"))

    def create_channel(self, name: str, description: str = "") -> dict[str, Any]:
        return dict(self._req("POST", "/v1/channel/create", {"name": name, "description": description}))

    def subscribe_channel(self, channel: str, member_name: str) -> dict[str, Any]:
        return dict(self._req("POST", "/v1/channel/sub", {"channel": channel, "member_name": member_name}))

    def unsubscribe_channel(self, channel: str, member_name: str) -> bool:
        res = self._req("POST", "/v1/channel/unsub", {"channel": channel, "member_name": member_name})
        return bool(res.get("ok"))

    def list_channel_subs(self, channel: str) -> list[str]:
        qs = urllib.parse.urlencode({"channel": channel})
        return list(self._req("GET", f"/v1/channel/subs?{qs}"))

    def latest_channel_ts(self, channel: str) -> Optional[float]:
        qs = urllib.parse.urlencode({"channel": channel})
        res = self._req("GET", f"/v1/channel/latest_ts?{qs}")
        val = res.get("ts") if isinstance(res, dict) else None
        return float(val) if val is not None else None

    def get_message(self, msg_id: int) -> Optional[dict[str, Any]]:
        res = self._req("GET", f"/v1/message?id={int(msg_id)}")
        if isinstance(res, dict) and "message" in res:
            return res["message"]
        return dict(res) if res else None

    def read_messages(
        self,
        limit: int = 10,
        since_id: Optional[int] = None,
        all_boards: bool = False,
        channel: Optional[str] = "general",
    ) -> list[dict[str, Any]]:
        q: dict[str, str] = {"limit": str(limit)}
        if since_id is not None:
            q["since"] = str(since_id)
        if all_boards:
            q["all_boards"] = "1"
        if channel is not None:
            q["channel"] = channel
        qs = urllib.parse.urlencode(q)
        return list(self._req("GET", f"/v1/read?{qs}"))

    def max_message_id(self) -> int:
        rows = self.read_messages(limit=1, channel="*")
        return max((int(r["id"]) for r in rows), default=0)

    def get_last_read(self, name: str, channel: Optional[str] = None) -> int:
        q: dict[str, str] = {"name": name}
        if channel is not None:
            q["channel"] = channel
        qs = urllib.parse.urlencode(q)
        res = self._req("GET", f"/v1/read/cursor?{qs}")
        return int(res.get("last_read_id", 0))

    def advance_last_read(self, name: str, msg_id: int, channel: Optional[str] = None) -> None:
        self._req("POST", "/v1/read/ack", {"name": name, "msg_id": msg_id, "channel": channel})

    def post_message(
        self,
        sender: str,
        body: str,
        kind: str = "post",
        reply_to: Optional[int] = None,
        mentions: Optional[list[str]] = None,
        channel: str = "general",
        severity: str = "info",
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        res = self._req(
            "POST",
            "/v1/post",
            {
                "sender": sender,
                "body": body,
                "kind": kind,
                "reply_to": reply_to,
                "mentions": mentions,
                "channel": channel,
                "severity": severity,
                "meta": meta,
            },
        )
        self._last_deliveries = res.get("deliveries", [])
        return dict(res.get("message", res))

    def edit_message(self, msg_id: int, new_body: str) -> Optional[dict[str, Any]]:
        res = self._req("POST", "/v1/edit", {"id": msg_id, "body": new_body})
        return res.get("message") if isinstance(res, dict) else None

    def delete_message(self, msg_id: int) -> bool:
        res = self._req("POST", "/v1/delete", {"id": msg_id})
        return bool(res.get("ok"))

    def dismiss_attention(self, msg_id: int) -> None:
        self._req("POST", "/v1/attention/dismiss", {"id": msg_id})

    def list_open_attentions(self, channel: Optional[str] = None) -> list[dict[str, Any]]:
        path = "/v1/attentions"
        if channel is not None:
            path += f"?{urllib.parse.urlencode({'channel': channel})}"
        return list(self._req("GET", path))

    def board_has_activity(self, board_name: str) -> bool:
        qs = urllib.parse.urlencode({"target_board": board_name})
        res = self._req("GET", f"/v1/board/activity?{qs}")
        return bool(res.get("active"))

    def create_delivery(
        self,
        message_id: int,
        target_name: str,
        status: str = "queued",
        attempts: int = 0,
        last_error: Optional[str] = None,
    ) -> dict[str, Any]:
        return dict(
            self._req(
                "POST",
                "/v1/delivery/create",
                {
                    "message_id": message_id,
                    "target_name": target_name,
                    "status": status,
                    "attempts": attempts,
                    "last_error": last_error,
                },
            )
        )

    def update_delivery(
        self,
        delivery_id: int,
        status: str,
        inc_attempt: bool = False,
        last_error: Optional[str] = None,
    ) -> None:
        self._req(
            "POST",
            "/v1/delivery/update",
            {
                "id": delivery_id,
                "status": status,
                "inc_attempt": inc_attempt,
                "last_error": last_error,
            },
        )

    def delete_delivery(self, delivery_id: int) -> bool:
        res = self._req("POST", "/v1/delivery/delete", {"id": delivery_id})
        return bool(res.get("ok"))

    def list_deliveries(self, include_all: bool = False, limit: int = 200) -> list[dict[str, Any]]:
        qs = urllib.parse.urlencode({"all": "1" if include_all else "0", "limit": str(limit)})
        return list(self._req("GET", f"/v1/deliveries?{qs}"))

    def prune_messages(
        self,
        keep: int = 500,
        days: Optional[float] = None,
        older_than_secs: Optional[float] = None,
        channel: Optional[str] = None,
        archive_path: Optional[str] = None,
    ) -> int:
        res = self._req(
            "POST",
            "/v1/prune",
            {"keep": keep, "days": days, "older_than_secs": older_than_secs, "channel": channel},
        )
        return int(res.get("deleted", 0))

    def compact(
        self,
        target_arg: str,
        message_text: str = "",
        sender: str = "remote",
        delay: float = 2.0,
        force: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        res = self._req(
            "POST",
            "/v1/compact",
            {
                "target": target_arg,
                "message": message_text,
                "sender": sender,
                "delay": delay,
                "force": force,
            },
        )
        return dict(res.get("message", {})), list(res.get("outcomes", []))


class RemoteDispatcher:
    """No-op client-side dispatcher; server dispatches on POST /v1/post."""

    def __init__(self, store: RemoteBoardStore) -> None:
        self.store = store

    def dispatch_message(self, msg: dict[str, Any], force: bool = False) -> list[dict[str, Any]]:
        return list(getattr(self.store, "_last_deliveries", []))

    def flush_once(self) -> tuple[int, int]:
        return (0, 0)

    def sync_members_with_herdr(self) -> list[dict[str, Any]]:
        return self.store.list_members()


def cmd_send(store: BoardStore, dispatcher: Dispatcher, args: argparse.Namespace) -> int:
    sender = resolve_caller_sender(store, args.sender)
    target = args.target.lstrip("@")
    m = store.get_member(target)
    machine = (m.get("machine") if m else None) or target
    files = [os.path.expanduser(f) for f in args.files]
    for f in files:
        if not os.path.exists(f):
            print(f"error: file not found: {f}", file=sys.stderr)
            return 1

    ts_bin = shutil.which("tailscale")
    if ts_bin:
        cmd = [ts_bin, "file", "cp", *files, f"{machine}:"]
    else:
        print("error: 'tailscale' not found in PATH", file=sys.stderr)
        return 1

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        print(f"error: send failed: {err}", file=sys.stderr)
        return proc.returncode

    file_desc = ", ".join(f"{os.path.basename(f)} ({os.path.getsize(f)}B)" for f in files)
    recv_cmd = f"board receive --dest {args.dest}" if args.dest else "board receive"
    note_s = f" — {args.note}" if args.note else ""
    body = f"@{target} sent {file_desc} via Taildrop{note_s}. Receive with: {recv_cmd}"
    msg = store.post_message(sender=sender, body=body, kind="send")
    deliveries = dispatcher.dispatch_message(msg)
    if args.json:
        print(json.dumps({"message": msg, "deliveries": deliveries, "machine": machine, "files": files}, indent=2))
    else:
        print(format_message_line(msg))
    return 0


def cmd_receive(args: argparse.Namespace) -> int:
    dest = os.path.expanduser(args.dest or "~/Downloads")
    os.makedirs(dest, exist_ok=True)
    ts_bin = shutil.which("tailscale")
    if ts_bin:
        cmd = [ts_bin, "file", "get", dest]
    else:
        print("error: 'tailscale' not found in PATH", file=sys.stderr)
        return 1
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout.strip())
    if proc.returncode != 0:
        err = (proc.stderr or f"exit {proc.returncode}").strip()
        print(f"error: receive failed: {err}", file=sys.stderr)
        return proc.returncode
    return 0


def _extract_host_only(raw_host: str) -> str:
    h = raw_host.strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end != -1 else h
    if h.count(":") == 1:
        return h.split(":", 1)[0]
    return h


def cmd_serve(store: BoardStore, dispatcher: Dispatcher, herdr: PaneDriver, args: argparse.Namespace) -> int:
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    bind_host = args.bind.strip().lower().strip("[]")
    is_loopback_bind = bind_host in loopback_hosts
    is_wildcard_bind = bind_host in ("0.0.0.0", "::", "")

    token = args.token or os.environ.get("BOARD_TOKEN")
    token_file: Optional[Path] = None
    if not is_loopback_bind and not token:
        print("error: --token (or BOARD_TOKEN) is required when binding to a non-loopback address", file=sys.stderr)
        return 1
    if not token:
        token = secrets.token_urlsafe(32)
        token_file = store.state_dir / "serve.token"
        fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(token_file, 0o600)

    db_lock = threading.RLock()
    max_body_bytes = 1_048_576
    allowed_hosts = set(loopback_hosts)
    if bind_host and not is_wildcard_bind:
        allowed_hosts.add(bind_host)

    class _LockedStoreProxy:
        def __init__(self, target: BoardStore, lock: threading.RLock) -> None:
            self._target = target
            self._lock = lock

        def __getattr__(self, name: str) -> Any:
            attr = getattr(self._target, name)
            if not callable(attr):
                return attr

            def _wrapped(*a: Any, **kw: Any) -> Any:
                with self._lock:
                    return attr(*a, **kw)

            return _wrapped

    def _get_req_store(req_board: Optional[str]) -> tuple[Any, Optional[BoardStore]]:
        b = (req_board or store.board_name).strip() or store.board_name
        if b == store.board_name:
            return _LockedStoreProxy(store, db_lock), None
        scoped = BoardStore(store.state_dir, store.db_file, board_name=b)
        return _LockedStoreProxy(scoped, threading.RLock()), scoped

    class _BadRequestError(ValueError):
        pass

    class BoardHTTPHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *a: Any) -> None:
            pass

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_origin_ok(self) -> tuple[bool, str]:
            raw_host = self.headers.get("Host", "")
            req_host = _extract_host_only(raw_host)
            if not req_host or any(c.isspace() for c in raw_host):
                return False, "invalid Host header"
            if is_loopback_bind and req_host not in loopback_hosts:
                return False, "forbidden Host"
            if not is_wildcard_bind and not is_loopback_bind and req_host not in allowed_hosts:
                return False, "forbidden Host"

            origin = self.headers.get("Origin")
            if origin is not None:
                parsed_org = urllib.parse.urlparse(origin)
                org_host = (parsed_org.hostname or "").lower()
                if parsed_org.scheme not in ("http", "https") or not org_host:
                    return False, "forbidden Origin"
                if is_loopback_bind and org_host not in loopback_hosts:
                    return False, "forbidden Origin"
                if not is_loopback_bind and org_host != req_host and org_host not in allowed_hosts:
                    return False, "forbidden Origin"
            return True, ""

        def _auth_ok(self) -> bool:
            hdr = self.headers.get("Authorization", "")
            return hmac.compare_digest(hdr, f"Bearer {token}")

        def _read_json(self) -> dict[str, Any]:
            ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                raise PermissionError("Content-Type must be application/json")
            try:
                ln = int(self.headers.get("Content-Length") or "0")
            except ValueError as exc:
                raise _BadRequestError("invalid Content-Length") from exc
            if ln < 0 or ln > max_body_bytes:
                raise _BadRequestError(f"invalid Content-Length: {ln}")
            raw = self.rfile.read(ln) if ln > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                raise _BadRequestError(f"invalid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise _BadRequestError("JSON body must be an object")
            return parsed

        @staticmethod
        def _req_str(data: dict[str, Any], key: str) -> str:
            val = data.get(key)
            if not isinstance(val, str) or not val.strip():
                raise _BadRequestError(f"missing or invalid '{key}'")
            return val

        @staticmethod
        def _qs_int(qs: dict[str, list[str]], key: str, default: Optional[int] = None) -> Optional[int]:
            if key not in qs or not qs[key]:
                return default
            try:
                return int(qs[key][0])
            except ValueError as exc:
                raise _BadRequestError(f"invalid integer query param '{key}'") from exc

        def do_GET(self) -> None:
            ok_ho, ho_err = self._host_origin_ok()
            if not ok_ho:
                self._send_json(403, {"error": ho_err})
                return
            if not self._auth_ok():
                self._send_json(401, {"error": "unauthorized"})
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            req_board = qs.get("board", [None])[0]
            req_store, owned_store = _get_req_store(req_board)
            try:
                if parsed.path == "/v1/health":
                    self._send_json(200, {"ok": True, "board": req_store.board_name})
                elif parsed.path == "/v1/members":
                    all_b = qs.get("all_boards", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(200, req_store.list_members(all_boards=all_b))
                elif parsed.path == "/v1/channels":
                    self._send_json(200, req_store.list_channels())
                elif parsed.path == "/v1/channel/subs":
                    ch = qs.get("channel", ["general"])[0]
                    self._send_json(200, req_store.list_channel_subs(ch))
                elif parsed.path == "/v1/channel/latest_ts":
                    ch = qs.get("channel", ["general"])[0]
                    self._send_json(200, {"ts": req_store.latest_channel_ts(ch)})
                elif parsed.path == "/v1/message":
                    mid = self._qs_int(qs, "id")
                    if mid is None:
                        raise _BadRequestError("missing 'id'")
                    self._send_json(200, {"message": req_store.get_message(mid)})
                elif parsed.path == "/v1/read":
                    limit = self._qs_int(qs, "limit", 10)
                    assert limit is not None
                    since = self._qs_int(qs, "since", None)
                    all_b = qs.get("all_boards", ["0"])[0] in ("1", "true", "yes")
                    ch = qs.get("channel", ["general"])[0]
                    self._send_json(200, req_store.read_messages(limit=limit, since_id=since, all_boards=all_b, channel=ch))
                elif parsed.path == "/v1/read/cursor":
                    name = qs.get("name", [""])[0]
                    if not name:
                        raise _BadRequestError("missing 'name'")
                    ch = qs.get("channel", [None])[0]
                    self._send_json(200, {"last_read_id": req_store.get_last_read(name, channel=ch)})
                elif parsed.path == "/v1/attentions":
                    ch = qs.get("channel", [None])[0]
                    self._send_json(200, req_store.list_open_attentions(channel=ch))
                elif parsed.path == "/v1/board/activity":
                    tb = qs.get("target_board", [req_store.board_name])[0]
                    self._send_json(200, {"active": req_store.board_has_activity(tb)})
                elif parsed.path == "/v1/deliveries":
                    inc_all = qs.get("all", ["0"])[0] in ("1", "true", "yes")
                    limit = self._qs_int(qs, "limit", 200)
                    assert limit is not None
                    self._send_json(200, req_store.list_deliveries(include_all=inc_all, limit=limit))
                else:
                    self._send_json(404, {"error": "not found"})
            except _BadRequestError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            finally:
                if owned_store is not None:
                    owned_store.close()

        def do_POST(self) -> None:
            ok_ho, ho_err = self._host_origin_ok()
            if not ok_ho:
                self._send_json(403, {"error": ho_err})
                return
            if not self._auth_ok():
                self._send_json(401, {"error": "unauthorized"})
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                data = self._read_json()
            except PermissionError as exc:
                self._send_json(415, {"error": str(exc)})
                return
            except _BadRequestError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            req_board = data.get("board") or qs.get("board", [None])[0]
            req_store, owned_store = _get_req_store(req_board)
            req_dispatcher = Dispatcher(req_store, herdr, local=dispatcher.local, db_path=dispatcher.db_path)
            try:
                if parsed.path == "/v1/post":
                    post_sender = data.get("sender") or "remote"
                    post_kind = data.get("kind") or "post"
                    if post_sender.strip().lstrip("@").lower() in get_human_handles() and post_kind != "hitl_reply":
                        remote_hk = self.headers.get("X-Board-Human-Key", "").strip()
                        expected_hk: Optional[str] = None
                        hk_file = store.state_dir / "human.key"
                        if hk_file.is_file():
                            try:
                                expected_hk = hk_file.read_text(encoding="utf-8").strip() or None
                            except OSError:
                                expected_hk = None
                        if expected_hk is None:
                            expected_hk = os.environ.get("BOARD_HUMAN_KEY", "").strip() or None
                        if not (remote_hk and expected_hk and hmac.compare_digest(remote_hk, expected_hk)):
                            self._send_json(
                                403,
                                {"error": f"@{post_sender.lstrip('@')} is a reserved human handle (BOARD_HUMAN_KEY required)"},
                            )
                            return
                    msg = req_store.post_message(
                        sender=post_sender,
                        body=data.get("body") or "",
                        kind=post_kind,
                        reply_to=data.get("reply_to"),
                        mentions=data.get("mentions"),
                        channel=data.get("channel") or "general",
                        severity=data.get("severity") or "info",
                        meta=data.get("meta"),
                    )
                    # db_lock is NOT held during slow driver subprocess dispatch calls
                    deliveries = req_dispatcher.dispatch_message(msg)
                    self._send_json(200, {"message": msg, "deliveries": deliveries})
                elif parsed.path == "/v1/edit":
                    msg_id = int(data["id"])
                    body = str(data.get("body", ""))
                    msg = req_store.edit_message(msg_id, body)
                    if msg is None:
                        self._send_json(404, {"error": "message not found"})
                    else:
                        self._send_json(200, {"message": msg})
                elif parsed.path == "/v1/delete":
                    ok = req_store.delete_message(int(data["id"]))
                    self._send_json(200, {"ok": ok})
                elif parsed.path == "/v1/register":
                    m = req_store.register_member(
                        name=self._req_str(data, "name"),
                        pane_id=data.get("pane_id"),
                        machine=data.get("machine"),
                        agent_kind=data.get("agent_kind"),
                        herdr_name=data.get("herdr_name"),
                        role=data.get("role"),
                        cwd=data.get("cwd"),
                        session_id=data.get("session_id"),
                        status=data.get("status") or "idle",
                    )
                    self._send_json(200, m)
                elif parsed.path == "/v1/unregister":
                    ok = req_store.unregister_member(self._req_str(data, "name"))
                    self._send_json(200, {"ok": ok})
                elif parsed.path == "/v1/member/status":
                    req_store.update_member_status(
                        name=self._req_str(data, "name"),
                        status=self._req_str(data, "status"),
                        agent_kind=data.get("agent_kind"),
                        herdr_name=data.get("herdr_name"),
                        cwd=data.get("cwd"),
                        session_id=data.get("session_id"),
                    )
                    self._send_json(200, {"ok": True})
                elif parsed.path == "/v1/channel/create":
                    c = req_store.create_channel(self._req_str(data, "name"), data.get("description", ""))
                    self._send_json(200, c)
                elif parsed.path == "/v1/channel/sub":
                    r = req_store.subscribe_channel(self._req_str(data, "channel"), self._req_str(data, "member_name"))
                    self._send_json(200, r)
                elif parsed.path == "/v1/channel/unsub":
                    ok = req_store.unsubscribe_channel(self._req_str(data, "channel"), self._req_str(data, "member_name"))
                    self._send_json(200, {"ok": ok})
                elif parsed.path == "/v1/read/ack":
                    req_store.advance_last_read(
                        self._req_str(data, "name"),
                        int(data["msg_id"]),
                        channel=data.get("channel"),
                    )
                    self._send_json(200, {"ok": True})
                elif parsed.path == "/v1/attention/dismiss":
                    req_store.dismiss_attention(int(data["id"]))
                    self._send_json(200, {"ok": True})
                elif parsed.path == "/v1/delivery/create":
                    rec = req_store.create_delivery(
                        message_id=int(data["message_id"]),
                        target_name=self._req_str(data, "target_name"),
                        status=data.get("status") or "queued",
                        attempts=int(data.get("attempts", 0)),
                        last_error=data.get("last_error"),
                    )
                    self._send_json(200, rec)
                elif parsed.path == "/v1/delivery/update":
                    req_store.update_delivery(
                        delivery_id=int(data["id"]),
                        status=self._req_str(data, "status"),
                        inc_attempt=bool(data.get("inc_attempt", False)),
                        last_error=data.get("last_error"),
                    )
                    self._send_json(200, {"ok": True})
                elif parsed.path == "/v1/delivery/delete":
                    ok = req_store.delete_delivery(int(data["id"]))
                    self._send_json(200, {"ok": ok})
                elif parsed.path == "/v1/prune":
                    deleted = req_store.prune_messages(
                        keep=int(data.get("keep", 500)),
                        days=data.get("days"),
                        older_than_secs=data.get("older_than_secs"),
                        channel=data.get("channel"),
                    )
                    self._send_json(200, {"deleted": deleted})
                elif parsed.path == "/v1/compact":
                    msg, outcomes = execute_compact(
                        req_store,
                        req_dispatcher,
                        herdr,
                        data.get("target", "self"),
                        data.get("message", ""),
                        data.get("sender", "remote"),
                        float(data.get("delay", 2.0)),
                        bool(data.get("force", False)),
                        False,
                        None,
                    )
                    self._send_json(200, {"message": msg, "outcomes": outcomes})
                else:
                    self._send_json(404, {"error": "not found"})
            except (_BadRequestError, KeyError, TypeError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            finally:
                if owned_store is not None:
                    owned_store.close()

    srv = http.server.ThreadingHTTPServer((args.bind, args.port), BoardHTTPHandler)
    if token_file is not None:
        print(f"board serve: generated token at {token_file} (mode 0600)", flush=True)
    print(f"board serve listening on http://{args.bind}:{args.port} (board={store.board_name}, auth=on)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def _prepare_tui_terminal() -> Optional[str]:
    """Ensure stdout/stdin are a TTY and probe terminfo with xterm-256color/xterm fallback."""
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        return "board TUI requires an interactive terminal (TTY)"
    cur_term = os.environ.get("TERM", "").strip()
    candidates: list[str] = []
    if cur_term:
        candidates.append(cur_term)
    for fb in ("xterm-256color", "xterm"):
        if fb not in candidates:
            candidates.append(fb)
    for term in candidates:
        os.environ["TERM"] = term
        try:
            curses.setupterm(term, sys.stdout.fileno())
            return None
        except curses.error:
            continue
    return f"unable to initialize terminal (TERM={cur_term or 'unset'})"


def main() -> int:
    args = parse_cli_args(sys.argv[1:])
    if args.skill:
        sys.stdout.write(render_skill())
        return 0

    herdr = create_pane_driver(args.pane_driver)
    if args.remote and args.subcommand != "serve":
        store: Any = RemoteBoardStore(args.remote, token=args.token, board_name=args.board)
        dispatcher: Any = RemoteDispatcher(store)
    else:
        state_dir, db_file = resolve_storage_paths(args.local, args.db)
        store = BoardStore(state_dir, db_file, board_name=args.board)
        dispatcher = Dispatcher(store, herdr, local=args.local, db_path=args.db)

    try:
        sub = args.subcommand
        if args.edit and sub is None:
            term_err = _prepare_tui_terminal()
            if term_err:
                print(term_err, file=sys.stderr)
                return 1
            def _run_edit(stdscr: curses.window) -> None:
                theme = init_theme(args.no_color)
                EditViewerTUI(store, dispatcher, theme).run(stdscr)
            curses.wrapper(_run_edit)
            return 0

        if sub is None or sub == "ui":
            term_err = _prepare_tui_terminal()
            if term_err:
                print(term_err, file=sys.stderr)
                return 1
            scope_label = "local" if args.local else ("custom" if args.db else "global")
            signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
            def _run_ui(stdscr: curses.window) -> None:
                theme = init_theme(args.no_color)
                BoardTUI(store, dispatcher, herdr, theme, scope_label, sender=getattr(args, "sender", None)).run(stdscr)
            try:
                curses.wrapper(_run_ui)
            except KeyboardInterrupt:
                pass
            return 0

        if sub == "dock":
            return cmd_dock(herdr, args, args.local, args.db, args.board)
        if sub == "register":
            return cmd_register(store, herdr, args)
        if sub == "unregister":
            return cmd_unregister(store, args)
        if sub == "members":
            return cmd_members(store, dispatcher, args)
        if sub == "post":
            return cmd_post(store, dispatcher, args)
        if sub == "read":
            return cmd_read(store, args)
        if sub == "watch":
            return cmd_watch(store, args)
        if sub == "wait":
            return cmd_wait(store, args)
        if sub == "channel":
            return cmd_channel(store, args)
        if sub == "ask":
            return cmd_ask(store, dispatcher, args)
        if sub == "prune":
            return cmd_prune(store, args)
        if sub == "serve":
            return cmd_serve(store, dispatcher, herdr, args)
        if sub == "send":
            return cmd_send(store, dispatcher, args)
        if sub == "receive":
            return cmd_receive(args)
        if sub == "queue":
            return cmd_queue(store, dispatcher, args)
        if sub == "_flush":
            return dispatcher.run_flush_daemon()
        if sub == "compact":
            return cmd_compact(store, dispatcher, herdr, args)
        if sub == "_compact_bg":
            return cmd_compact_bg(herdr, dispatcher, args)
        if sub == "edit":
            return cmd_edit_msg(store, args)
        if sub == "delete":
            return cmd_delete_msg(store, args)
        if sub == "whoami":
            return cmd_whoami(store, herdr, args)
        if sub == "doctor":
            return cmd_doctor(store, herdr, args)
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
