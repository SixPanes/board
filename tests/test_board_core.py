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
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_file = self.state_dir / "board.db"
        self.store = board.BoardStore(self.state_dir, self.db_file, board_name="test")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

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


if __name__ == "__main__":
    unittest.main()
