"""Core store, #channels, HITL ask, cooldown, prune, and HTTP serve/--remote tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import board  # noqa: E402


class TestBoardCore(unittest.TestCase):
    def setUp(self) -> None:
        self._old_notify_prefix = os.environ.get("BOARD_NOTIFY_PREFIX")
        os.environ["BOARD_NOTIFY_PREFIX"] = "[UNIT TEST — safe to ignore] "
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_file = self.state_dir / "board.db"
        self.store = board.BoardStore(self.state_dir, self.db_file, board_name="test")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()
        if self._old_notify_prefix is None:
            os.environ.pop("BOARD_NOTIFY_PREFIX", None)
        else:
            os.environ["BOARD_NOTIFY_PREFIX"] = self._old_notify_prefix

    def test_members_and_messages_crud(self) -> None:
        rec = self.store.register_member("alice", pane_id="%1", role="worker")
        self.assertEqual(rec["name"], "alice")
        self.assertEqual(len(self.store.list_members()), 1)

        msg = self.store.post_message(sender="bob", body="hello @alice", channel="general")
        self.assertEqual(msg["sender"], "bob")
        self.assertIn("alice", json.loads(msg["mentions_json"]))

        msgs = self.store.read_messages(limit=10, channel="general")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["body"], "hello @alice")

        edited = self.store.edit_message(msg["id"], "hello @alice (edited)")
        self.assertIsNotNone(edited)
        self.assertEqual(edited["body"], "hello @alice (edited)")

        self.assertTrue(self.store.delete_message(msg["id"]))
        self.assertEqual(self.store.read_messages(limit=10, channel="general"), [])
        self.assertTrue(self.store.unregister_member("alice"))

    def test_channels_sub_and_filtering(self) -> None:
        ch = self.store.create_channel("quota", "Quota alerts")
        self.assertEqual(ch["name"], "quota")
        self.store.register_member("watcher")
        sub = self.store.subscribe_channel("quota", "watcher")
        self.assertEqual(sub["member_name"], "watcher")

        self.store.post_message(sender="bot", body="quota 50%", channel="quota", severity="warn")
        self.store.post_message(sender="bot", body="general hi", channel="general")

        q_msgs = self.store.read_messages(channel="quota")
        self.assertEqual(len(q_msgs), 1)
        self.assertEqual(q_msgs[0]["severity"], "warn")

        all_msgs = self.store.read_messages(channel="*")
        self.assertEqual(len(all_msgs), 2)
        self.assertTrue(self.store.unsubscribe_channel("quota", "watcher"))

    def test_human_handles_env(self) -> None:
        old = os.environ.get("BOARD_HUMAN")
        try:
            os.environ.pop("BOARD_HUMAN", None)
            self.assertEqual(board.get_human_handles(), {"human", "user"})
            os.environ["BOARD_HUMAN"] = "operator, @Human, admin"
            self.assertEqual(board.get_human_handles(), {"operator", "human", "admin"})
        finally:
            if old is None:
                os.environ.pop("BOARD_HUMAN", None)
            else:
                os.environ["BOARD_HUMAN"] = old

    def test_prune_and_archive(self) -> None:
        for i in range(5):
            self.store.post_message(sender="bot", body=f"msg {i}", channel="general")
        archive = self.state_dir / "archive.jsonl"
        deleted = self.store.prune_messages(keep=2, archive_path=str(archive))
        self.assertEqual(deleted, 3)
        remaining = self.store.read_messages(limit=10, channel="general")
        self.assertEqual(len(remaining), 2)
        self.assertEqual(len(archive.read_text(encoding="utf-8").splitlines()), 3)

    def test_cooldown_and_ask_cli(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        env = {**os.environ, "BOARD_HUMAN": "human,operator"}
        r1 = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "post", "alert 1", "--as", "bot", "-c", "alerts", "--cooldown", "60s", "--no-dispatch"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "post", "alert 2", "--as", "bot", "-c", "alerts", "--cooldown", "60s", "--no-dispatch"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.store.read_messages(channel="alerts")), 1)

        def _reply_soon() -> None:
            time.sleep(0.25)
            msgs = self.store.read_messages(limit=5, channel="general")
            if msgs:
                self.store.post_message(sender="operator", body="yes", reply_to=msgs[-1]["id"], channel="general")

        t = threading.Thread(target=_reply_soon, daemon=True)
        t.start()
        r_ask = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "ask", "@operator", "Ship it?", "--as", "bot", "--choices", "yes,no", "--timeout", "3", "--json"],
            capture_output=True, text=True, env=env,
        )
        t.join(timeout=2)
        self.assertEqual(r_ask.returncode, 0, r_ask.stderr)
        self.assertEqual(json.loads(r_ask.stdout)["body"], "yes")

    def test_serve_and_remote_store(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        proc = subprocess.Popen(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "serve", "--bind", "127.0.0.1", "--port", str(port), "--token", "secret123"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            ready = False
            remote = board.RemoteBoardStore(f"http://127.0.0.1:{port}/", token="secret123", board_name="test")
            while time.monotonic() < deadline:
                try:
                    health = remote._req("GET", "/v1/health")
                    if health.get("ok"):
                        ready = True
                        break
                except Exception:
                    time.sleep(0.1)
            self.assertTrue(ready, "board serve did not become ready")

            remote.register_member("worker-b", machine="remote-box")
            m = remote.post_message(sender="worker-b", body="hello remote", channel="general")
            self.assertEqual(m["sender"], "worker-b")
            msgs = remote.read_messages(limit=10, channel="general")
            self.assertEqual(len(msgs), 1)
            self.assertEqual(remote.prune_messages(keep=1), 0)

            bad_remote = board.RemoteBoardStore(f"http://127.0.0.1:{port}", token="wrong", board_name="test")
            with self.assertRaises(RuntimeError):
                bad_remote.list_members()
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_serve_requires_token_on_non_loopback(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        env = {k: v for k, v in os.environ.items() if k != "BOARD_TOKEN"}
        r = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "serve", "--bind", "0.0.0.0"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("required", r.stderr)

    def test_reply_auto_notifies_parent_sender(self) -> None:
        class _FakeHerdr:
            enabled = True

            def __init__(self) -> None:
                self.prompted: list[tuple[str, str]] = []

            def agent_list(self, machine=None):
                return [
                    {"name": "coordinator", "pane_id": "%1", "agent_status": "idle"},
                    {"name": "scripts", "pane_id": "%2", "agent_status": "idle"},
                ]

            def pane_get(self, pane_id: str):
                return None

            def agent_prompt(self, target: str, text: str, machine=None):
                self.prompted.append((target, text))
                return True, None

            def notify(self, title: str, body: str) -> None:
                pass

        self.store.register_member("coordinator", pane_id="%1")
        self.store.register_member("scripts", pane_id="%2")
        fake_herdr = _FakeHerdr()
        dispatcher = board.Dispatcher(self.store, fake_herdr, local=True, db_path=str(self.db_file))

        # 1. Reply without @mention auto-delivers to parent's sender
        parent = self.store.post_message(sender="coordinator", body="@scripts please run task")
        reply = self.store.post_message(sender="scripts", body="done!", reply_to=parent["id"])
        deliveries = dispatcher.dispatch_message(reply)
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["target_name"], "coordinator")
        self.assertEqual(deliveries[0]["status"], "sent")
        self.assertEqual(len(fake_herdr.prompted), 1)

        # 2. Reply WITH explicit @mention does not duplicate delivery
        reply2 = self.store.post_message(sender="scripts", body="@coordinator all good", reply_to=parent["id"])
        deliveries2 = dispatcher.dispatch_message(reply2)
        self.assertEqual(len(deliveries2), 1)
        self.assertEqual(deliveries2[0]["target_name"], "coordinator")

        # 3. Replying to your own message does not self-deliver
        self_reply = self.store.post_message(sender="coordinator", body="followup note", reply_to=parent["id"])
        self.assertEqual(dispatcher.dispatch_message(self_reply), [])

        # 4. Replying to a human message creates an attention delivery
        h_parent = self.store.post_message(sender="human", body="@scripts check status")
        h_reply = self.store.post_message(sender="scripts", body="all green", reply_to=h_parent["id"])
        h_deliveries = dispatcher.dispatch_message(h_reply)
        self.assertEqual(len(h_deliveries), 1)
        self.assertEqual(h_deliveries[0]["target_name"], "human")
        self.assertEqual(h_deliveries[0]["status"], "attention")

        # 5. Nonexistent reply_to degrades cleanly
        orphan = self.store.post_message(sender="scripts", body="orphan reply", reply_to=999999)
        self.assertEqual(dispatcher.dispatch_message(orphan), [])

    def test_skill_flag_and_anti_drift(self) -> None:
        import argparse
        import re

        board_py = str(REPO_ROOT / "board.py")
        missing_dir = self.state_dir / "never_created_dir"
        missing_db = missing_dir / "board.db"
        env = {
            **os.environ,
            "BOARD_STATE_DIR": str(missing_dir),
            "BOARD_REMOTE": "http://127.0.0.1:1",
        }
        r = subprocess.run(
            [sys.executable, board_py, "--db", str(missing_db), "--skill"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertNotIn("\x1b", r.stdout)
        self.assertFalse(missing_dir.exists(), "--skill must not touch filesystem or DB")

        # Parse flat YAML frontmatter
        self.assertTrue(r.stdout.startswith("---\n"))
        parts = r.stdout.split("\n---\n", 1)
        self.assertEqual(len(parts), 2, "missing closing YAML frontmatter delimiter")
        fm_lines = parts[0].splitlines()[1:]
        fm: dict[str, str] = {}
        for line in fm_lines:
            self.assertFalse(line.startswith((" ", "\t", "-")), f"nested YAML disallowed: {line!r}")
            self.assertIn(":", line)
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()

        self.assertEqual(fm.get("name"), "board")
        self.assertEqual(fm.get("version"), board.__version__)
        self.assertTrue(fm.get("description"))
        self.assertEqual(fm.get("requires"), "python>=3.10, stdlib only")
        self.assertIn("mkdir -p ~/.agents/skills/board && board --skill > ~/.agents/skills/board/SKILL.md", r.stdout)

        # Anti-drift: every argparse subcommand must appear in --skill output
        _, parser = board.build_cli_parser()
        subcommands: list[str] = []
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                subcommands.extend(action.choices.keys())
        self.assertGreater(len(subcommands), 0)
        body = parts[1]
        for sub in subcommands:
            self.assertRegex(
                body,
                rf"(?<![A-Za-z0-9_-]){re.escape(sub)}(?![A-Za-z0-9_-])",
                f"subcommand '{sub}' missing from board --skill output",
            )

    def test_empty_prompt_guard_parser(self) -> None:
        rule = "─" * 40
        # Empty prompt boxes -> clear
        self.assertFalse(board.pane_has_unsent_input(f"output line\n{rule}\n>\n{rule}\nesc to cancel"))
        self.assertFalse(board.pane_has_unsent_input(f"output line\n{rule}\n>   \n{rule}\nstatus"))
        self.assertFalse(board.pane_has_unsent_input(f"output line\n{rule}\n›\n{rule}\nstatus"))
        self.assertFalse(board.pane_has_unsent_input(f"{rule}\n│ > │\n{rule}"))
        # Stray single letter -> unsent input
        self.assertTrue(board.pane_has_unsent_input(f"output\n{rule}\n> a\n{rule}\nesc to cancel"))
        self.assertTrue(board.pane_has_unsent_input(f"output\n{rule}\n› x\n{rule}\nstatus"))
        self.assertTrue(board.pane_has_unsent_input(f"{rule}\n│ > k │\n{rule}"))
        # Multi-line draft -> unsent input
        self.assertTrue(board.pane_has_unsent_input(f"output\n{rule}\n> first line\n  second line\n{rule}\nstatus"))
        self.assertTrue(board.pane_has_unsent_input(f"output\n{rule}\n>\n  continuation draft\n{rule}\nstatus"))
        # Graceful degradation on empty / plain shell output
        self.assertFalse(board.pane_has_unsent_input(""))
        self.assertFalse(board.pane_has_unsent_input("user@host:~/Work$ ls -la\nREADME.md\n"))

    def test_empty_prompt_guard_defer_recover_and_debounced_alert(self) -> None:
        import io
        from contextlib import redirect_stdout

        rule = "─" * 40

        class _FakePromptDriver:
            enabled = True

            def __init__(self) -> None:
                self.visible: dict[str, tuple[bool, str]] = {}
                self.prompted: list[tuple[str, str]] = []
                self.notified: list[tuple[str, str]] = []

            def agent_list(self, machine=None):
                return [{"name": "worker", "pane_id": "w1:p2", "agent_status": "idle"}]

            def pane_get(self, pane_id: str, machine=None):
                return None

            def pane_read_visible(self, target: str, lines: int = 12, machine=None):
                return self.visible.get(target, (False, "unconfigured"))

            def agent_prompt(self, target: str, text: str, machine=None):
                self.prompted.append((target, text))
                return True, ""

            def notify(self, title: str, body: str) -> None:
                self.notified.append((title, body))

        self.store.register_member("worker", pane_id="w1:p2", role="dev")
        drv = _FakePromptDriver()
        dispatcher = board.Dispatcher(self.store, drv, local=True, db_path=str(self.db_file))
        dispatcher.spawn_background_flush = lambda: None  # type: ignore[method-assign]

        # 1. Empty prompt -> delivers immediately
        drv.visible["w1:p2"] = (True, f"{rule}\n>\n{rule}\nstatus")
        m1 = self.store.post_message(sender="coord", body="@worker ping 1")
        d1 = dispatcher.dispatch_message(m1)
        self.assertEqual(len(d1), 1)
        self.assertEqual(d1[0]["status"], "sent")
        self.assertEqual(len(drv.prompted), 1)

        # 2. Stray letter '> a' -> defers without injecting or spamming alert
        drv.visible["w1:p2"] = (True, f"{rule}\n> a\n{rule}\nstatus")
        m2 = self.store.post_message(sender="coord", body="@worker ping 2")
        d2 = dispatcher.dispatch_message(m2)
        self.assertEqual(len(d2), 1)
        self.assertEqual(d2[0]["status"], "deferred_typing")
        self.assertEqual(len(drv.prompted), 1)
        self.assertEqual(len(drv.notified), 0)

        # 3. Multi-line draft -> also defers; CLI members surfaces standby state
        drv.visible["w1:p2"] = (True, f"{rule}\n> draft line 1\n  draft line 2\n{rule}\nstatus")
        m3 = self.store.post_message(sender="coord", body="@worker ping 3")
        d3 = dispatcher.dispatch_message(m3)
        self.assertEqual(d3[0]["status"], "deferred_typing")
        self.assertEqual(len(drv.prompted), 1)

        buf = io.StringIO()
        ns = type("Args", (), {"sync": False, "json": False})()
        with redirect_stdout(buf):
            board.cmd_members(self.store, dispatcher, ns)
        self.assertIn("standby (unsent input, 2 queued)", buf.getvalue())

        # 4. Debounced alert: no alert before grace window, ONE alert after >= 15s, no repeat spam
        base_ts = time.time()
        sent_n, rem_n = dispatcher.flush_once(now=base_ts + 5.0)
        self.assertEqual((sent_n, rem_n), (0, 2))
        self.assertEqual(len(drv.notified), 0)

        sent_n, rem_n = dispatcher.flush_once(now=base_ts + 20.0)
        self.assertEqual((sent_n, rem_n), (0, 2))
        self.assertEqual(len(drv.notified), 1)
        self.assertIn("@worker has unsent input — 2 msg(s) waiting", drv.notified[0][0])

        # Second check while still blocked does NOT fire duplicate alert
        dispatcher.flush_once(now=base_ts + 40.0)
        self.assertEqual(len(drv.notified), 1)

        # 5. Recovery when prompt clears -> auto-delivers batched msgs and resets alert state
        drv.visible["w1:p2"] = (True, f"{rule}\n>\n{rule}\nstatus")
        sent_n, rem_n = dispatcher.flush_once(now=base_ts + 45.0)
        self.assertEqual((sent_n, rem_n), (2, 0))
        self.assertEqual(len(drv.prompted), 2)

        # 6. Alert state was reset: a new draft block fires a fresh single alert after grace
        drv.visible["w1:p2"] = (True, f"{rule}\n> z\n{rule}\nstatus")
        m4 = self.store.post_message(sender="coord", body="@worker ping 4")
        d4 = dispatcher.dispatch_message(m4)
        self.assertEqual(d4[0]["status"], "deferred_typing")
        dispatcher.flush_once(now=time.time() + 20.0)
        self.assertEqual(len(drv.notified), 2)

        # 7. Graceful degradation when pane_read_visible fails -> delivers
        drv.visible["w1:p2"] = (False, "pane_not_found")
        sent_n, rem_n = dispatcher.flush_once(now=time.time() + 25.0)
        self.assertEqual((sent_n, rem_n), (1, 0))

    def test_semantic_severity_and_sidebar_alerts(self) -> None:
        # 1. Strict semantic severity mapping (warnings/deferred/errors NEVER 'ok')
        self.assertEqual(board.delivery_severity("sent"), "ok")
        self.assertEqual(board.delivery_severity("deferred_typing", "unsent input in pane"), "warn")
        self.assertEqual(board.delivery_severity("queued", "retry backoff"), "warn")
        self.assertEqual(board.delivery_severity("failed", "pane missing"), "err")
        self.assertEqual(board.delivery_severity("queued", "circuit open for offline machine 'box'"), "err")

        self.assertEqual(board.chat_line_severity("posted #1 (@a:sent)", kind="status"), "ok")
        self.assertEqual(board.chat_line_severity("posted #2 (@a:sent, @b:deferred_typing)", kind="status"), "warn")
        self.assertEqual(board.chat_line_severity("posted #3 (@a:sent, @b:failed)", kind="status"), "err")
        self.assertEqual(board.chat_line_severity("-> @worker: deferred (unsent input in pane)"), "warn")
        self.assertEqual(board.chat_line_severity("-> @worker: failed (unreachable)"), "err")
        self.assertEqual(board.chat_line_severity("disk warning", msg_severity="warn"), "warn")
        self.assertEqual(board.chat_line_severity("node down", msg_severity="alert"), "err")
        self.assertEqual(board.chat_line_severity("normal chat message"), "normal")

        # 2. Sidebar alert aggregation, deduplication, ordering, and auto-collapse
        members = [
            {"name": "alpha", "status": "idle", "machine": None, "role": "dev"},
            {"name": "beta", "status": "idle", "machine": "remote-box", "role": "ops"},
        ]
        # Auto-collapses to [] when empty
        self.assertEqual(board.compute_sidebar_alerts(members, [], circuit_open_machines=set()), [])

        pending = [
            {"id": 1, "message_id": 10, "target_name": "alpha", "status": "deferred_typing", "attempts": 0, "last_error": "unsent input in pane"},
            {"id": 2, "message_id": 11, "target_name": "alpha", "status": "deferred_typing", "attempts": 0, "last_error": "unsent input in pane"},
            {"id": 3, "message_id": 12, "target_name": "alpha", "status": "queued", "attempts": 2, "last_error": "retrying"},
            {"id": 4, "message_id": 13, "target_name": "beta", "status": "queued", "attempts": 0, "last_error": None},
            {"id": 5, "message_id": 14, "target_name": "gamma", "status": "failed", "attempts": 1, "last_error": "pane missing"},
        ]
        alerts = board.compute_sidebar_alerts(members, pending, circuit_open_machines={"remote-box"})
        # Red ('err') alerts come before amber ('warn') alerts
        self.assertEqual([a["severity"] for a in alerts], ["err", "err", "warn", "warn"])
        by_key = {(a["target"], a["kind"]): a for a in alerts}
        self.assertEqual(by_key[("alpha", "unsent_draft")]["count"], 2)
        self.assertIn("⚠ @alpha unsent draft (2)", by_key[("alpha", "unsent_draft")]["label"])
        self.assertEqual(by_key[("alpha", "retry")]["count"], 1)
        self.assertEqual(by_key[("beta", "unreachable")]["severity"], "err")
        self.assertEqual(by_key[("gamma", "failed")]["severity"], "err")

        # 3. Headless BoardTUI._draw() pinned ALERTS strip, auto-collapse, and semantic colors
        class _RecWin:
            def __init__(self, h: int, w: int) -> None:
                self.h, self.w = h, w
                self.calls: list[tuple[int, int, str, int]] = []

            def getmaxyx(self) -> tuple[int, int]:
                return self.h, self.w

            def addstr(self, y: int, x: int, s: str, attr: int = 0) -> None:
                self.calls.append((y, x, s, attr))

            def addnstr(self, y: int, x: int, s: str, n: int, attr: int = 0) -> None:
                self.calls.append((y, x, s[:n], attr))

            def move(self, y: int, x: int) -> None:
                pass

        theme = {"accent": 1, "ok": 2, "warn": 3, "err": 4, "dim": 5, "sel": 6, "normal": 7, "names": [8]}
        drv = board.StandaloneDriver()
        disp = board.Dispatcher(self.store, drv, local=True, db_path=str(self.db_file))
        tui = board.BoardTUI(self.store, disp, drv, theme, "local", sender="human")
        tui.notice = "posted #10 (@alpha:deferred_typing)"

        msgs = [
            {"id": 10, "ts": time.time(), "sender": "sys", "body": "-> @alpha: deferred (unsent input in pane)", "severity": "warn", "kind": "system", "reply_to": None},
            {"id": 11, "ts": time.time(), "sender": "sys", "body": "-> @gamma: failed (pane missing)", "severity": "alert", "kind": "system", "reply_to": None},
        ]
        win1 = _RecWin(30, 100)
        tui._draw(win1, 30, 100, members, msgs, pending[:2])

        # ALERTS pinned at y == 2 (above ROSTER) in RED (err), while QUEUE items stay amber (warn)
        alert_hdr = [c for c in win1.calls if "ALERTS (1)" in c[2]]
        alert_row = [c for c in win1.calls if "unsent draft" in c[2]]
        queue_row = [c for c in win1.calls if "[typing]" in c[2]]
        roster_hdr = [c for c in win1.calls if "ROSTER (" in c[2]]
        self.assertEqual(len(alert_hdr), 1)
        self.assertEqual(len(alert_row), 1)
        self.assertEqual(len(roster_hdr), 1)
        self.assertEqual(alert_hdr[0][0], 2)
        self.assertEqual(alert_hdr[0][3], theme["err"])
        self.assertEqual(alert_row[0][3], theme["err"])
        self.assertTrue(queue_row and all(c[3] == theme["warn"] for c in queue_row))
        self.assertGreater(roster_hdr[0][0], alert_hdr[0][0])

        notice_calls = [c for c in win1.calls if "deferred_typing" in c[2]]
        self.assertTrue(notice_calls)
        self.assertEqual(notice_calls[0][3], theme["warn"])

        warn_chat = [c for c in win1.calls if "unsent input in pane" in c[2]]
        err_chat = [c for c in win1.calls if "pane missing" in c[2]]
        self.assertTrue(warn_chat and all(c[3] == theme["warn"] for c in warn_chat))
        self.assertTrue(err_chat and all(c[3] == theme["err"] for c in err_chat))

        # Auto-collapse to 0 lines when pending alerts clear -> ROSTER moves back to y == 2
        win2 = _RecWin(30, 100)
        tui._draw(win2, 30, 100, members, msgs, [])
        self.assertEqual([c for c in win2.calls if "ALERTS (" in c[2]], [])
        roster_hdr2 = [c for c in win2.calls if "ROSTER (" in c[2]]
        self.assertEqual(len(roster_hdr2), 1)
        self.assertEqual(roster_hdr2[0][0], 2)

    def test_adaptive_flush_watchdog_and_loop_safe_failure_notice(self) -> None:
        # 1. Adaptive backoff schedule: 1s (<60s), 3s (60..300s), 5s (>=300s)
        self.assertEqual(board.adaptive_flush_interval(0.0), 1.0)
        self.assertEqual(board.adaptive_flush_interval(59.9), 1.0)
        self.assertEqual(board.adaptive_flush_interval(60.0), 3.0)
        self.assertEqual(board.adaptive_flush_interval(299.9), 3.0)
        self.assertEqual(board.adaptive_flush_interval(300.0), 5.0)
        self.assertEqual(board.adaptive_flush_interval(3600.0), 5.0)

        # 2. TUI refresh watchdog spawns background flush when pending > 0 (throttled every 5s)
        class _EnabledDrv(board.StandaloneDriver):
            @property
            def enabled(self) -> bool:
                return True

        drv = _EnabledDrv()
        disp = board.Dispatcher(self.store, drv, local=True, db_path=str(self.db_file))
        kicks: list[int] = []
        disp.spawn_background_flush = lambda: kicks.append(1)  # type: ignore[method-assign]
        theme = {"accent": 1, "ok": 2, "warn": 3, "err": 4, "dim": 5, "sel": 6, "normal": 7, "names": [8]}
        tui = board.BoardTUI(self.store, disp, drv, theme, "local", sender="human")

        # Empty pending -> no kick
        self.assertFalse(tui._maybe_ensure_flush([], now=100.0))
        self.assertEqual(len(kicks), 0)
        # Actionable pending -> kicks once, then throttled until +5s
        pend = [{"id": 1, "status": "deferred_typing"}]
        self.assertTrue(tui._maybe_ensure_flush(pend, now=100.0))
        self.assertFalse(tui._maybe_ensure_flush(pend, now=103.0))
        self.assertTrue(tui._maybe_ensure_flush(pend, now=105.0))
        self.assertEqual(len(kicks), 2)

        # 3. Loop-safe sender continuation on terminal failure (no recursion even when sender is also unavailable)
        class _FailDrv:
            enabled = True

            def __init__(self) -> None:
                self.agents: list[dict[str, object]] = [
                    {"name": "alice", "pane_id": "w1:p1", "agent_status": "idle"},
                ]
                self.prompted: list[tuple[str, str]] = []
                self.notified: list[tuple[str, str]] = []

            def agent_list(self, machine=None):
                return list(self.agents) if not machine else []

            def pane_get(self, pane_id: str, machine=None):
                return None

            def agent_prompt(self, target: str, text: str, machine=None):
                self.prompted.append((target, text))
                return True, ""

            def notify(self, title: str, body: str) -> None:
                self.notified.append((title, body))

        fdrv = _FailDrv()
        fdisp = board.Dispatcher(self.store, fdrv, local=True, db_path=str(self.db_file))
        fdisp.spawn_background_flush = lambda: None  # type: ignore[method-assign]
        self.store.register_member("alice", pane_id="w1:p1")
        self.store.register_member("ghost", pane_id=None)

        # Case A: alice -> ghost (unavailable) -> alice receives ONE failure continuation notice
        msg_a = self.store.post_message(sender="alice", body="@ghost status?")
        res_a = fdisp.dispatch_message(msg_a)
        self.assertEqual(res_a[0]["status"], "failed")
        self.assertEqual(len(fdrv.prompted), 1)
        self.assertEqual(fdrv.prompted[0][0], "alice")
        self.assertIn("[board] delivery failed:", fdrv.prompted[0][1])
        self.assertIn("@ghost", fdrv.prompted[0][1])

        # Case B: Both sender ('gone_sender') and target ('ghost') unavailable -> NO infinite recursion
        self.store.register_member("gone_sender", pane_id=None)
        fdrv.agents = []
        msg_b = self.store.post_message(sender="gone_sender", body="@ghost hello")
        res_b = fdisp.dispatch_message(msg_b)
        self.assertEqual(res_b[0]["status"], "failed")
        fail_msgs = [m for m in self.store.read_messages(limit=50) if m.get("kind") == "delivery_failed" and m.get("reply_to") == msg_b["id"]]
        self.assertEqual(len(fail_msgs), 1)
        # Calling _notify_sender_delivery_failed on a delivery_failed message itself is a strict no-op
        self.assertIsNone(fdisp._notify_sender_delivery_failed(fail_msgs[0], "gone_sender", "still gone"))

        # Case C: Remote machine offline/circuit-open > 300s -> waits before 300s, fails + notifies once after > 300s
        self.store.register_member("mac_box", pane_id="w9:p1", machine="remote-mac", status="offline")
        board.HerdrDriver._trip_circuit("remote-mac")
        try:
            msg_c = self.store.post_message(sender="human", body="@mac_box run check")
            self.store.create_delivery(msg_c["id"], "mac_box", status="queued", attempts=0)
            t0 = time.time()
            # At t0 and t0+120s -> still waiting (remaining=1)
            self.assertEqual(fdisp.flush_once(now=t0), (0, 1))
            self.assertEqual(fdisp.flush_once(now=t0 + 120.0), (0, 1))
            # Past 300s -> terminal failure + human desktop/herdr notify, remaining=0
            self.assertEqual(fdisp.flush_once(now=t0 + 305.0), (0, 0))
            self.assertTrue(any("mac_box" in t for t, _ in fdrv.notified))
        finally:
            board.HerdrDriver.reset_circuit("remote-mac")

    def test_notify_env_controls_prefix_and_suppression(self) -> None:
        from unittest.mock import patch

        # 1. BOARD_NOTIFY_PREFIX prepends prefix to notification title
        with patch.dict(os.environ, {"BOARD_NOTIFY_PREFIX": "[UNIT TEST — safe to ignore] ", "BOARD_NO_NOTIFY": ""}):
            self.assertEqual(
                board._prepare_notification_title("board: ping"),
                "[UNIT TEST — safe to ignore] board: ping",
            )
            with patch("shutil.which", return_value="/usr/bin/notify-send"), patch("subprocess.Popen") as mock_popen:
                board.notify_desktop("board: ping", "hello")
                mock_popen.assert_called_once()
                cmd = mock_popen.call_args[0][0]
                self.assertEqual(cmd[3], "[UNIT TEST — safe to ignore] board: ping")

        # 2. BOARD_NO_NOTIFY=1 suppresses desktop, Herdr, and tmux notifications
        with patch.dict(os.environ, {"BOARD_NO_NOTIFY": "1"}):
            self.assertIsNone(board._prepare_notification_title("board: ping"))
            with patch("shutil.which", return_value="/usr/bin/notify-send"), patch("subprocess.Popen") as mock_popen:
                board.notify_desktop("board: ping", "hello")
                mock_popen.assert_not_called()
            hdrv = board.HerdrDriver(force_enable=True)
            with patch.object(hdrv, "_run") as mock_hrun:
                hdrv.notify("board: ping", "hello")
                mock_hrun.assert_not_called()
            tdrv = board.TmuxDriver(force_enable=True)
            with patch.object(tdrv, "_run") as mock_trun:
                tdrv.notify("board: ping", "hello")
                mock_trun.assert_not_called()


if __name__ == "__main__":
    unittest.main()
