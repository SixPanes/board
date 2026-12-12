"""HITL v2, local security, and functional bugfix tests (ask isolation, cursors, watch/wait -c, mentions)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import board  # noqa: E402


class TestHitlAndBugs(unittest.TestCase):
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

    def test_concurrent_asks_reply_to_isolation_and_json(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        env = {**os.environ, "BOARD_HUMAN": "human,operator"}

        p_a = subprocess.Popen(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "ask", "@operator", "Question A?", "--as", "alice", "--choices", "yes,no", "--timeout", "5", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        p_b = subprocess.Popen(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "ask", "@operator", "Question B?", "--as", "bob", "--choices", "go,stop", "--timeout", "5", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            deadline = time.monotonic() + 3.0
            asks: list[dict] = []
            while time.monotonic() < deadline:
                asks = [m for m in self.store.read_messages(limit=10, channel="general") if m["kind"] == "ask"]
                if len(asks) >= 2:
                    break
                time.sleep(0.05)
            self.assertEqual(len(asks), 2)
            ask_a = next(m for m in asks if "Question A?" in m["body"])
            ask_b = next(m for m in asks if "Question B?" in m["body"])

            # Reply only to ask_b first; ask_a must remain blocked
            self.store.post_message(sender="operator", body="@bob stop", kind="hitl_reply", reply_to=ask_b["id"], channel="general")
            out_b, err_b = p_b.communicate(timeout=4)
            self.assertEqual(p_b.returncode, 0, err_b)
            self.assertIsNone(p_a.poll(), "ask_a should NOT resolve on reply to ask_b")

            data_b = json.loads(out_b)
            self.assertEqual(data_b["ask_id"], ask_b["id"])
            self.assertEqual(data_b["by"], "operator")
            self.assertEqual(data_b["choice"], "stop")
            self.assertEqual(data_b["index"], 2)

            # Now reply to ask_a
            self.store.post_message(sender="operator", body="@alice yes", kind="hitl_reply", reply_to=ask_a["id"], channel="general")
            out_a, err_a = p_a.communicate(timeout=4)
            self.assertEqual(p_a.returncode, 0, err_a)
            data_a = json.loads(out_a)
            self.assertEqual(data_a["ask_id"], ask_a["id"])
            self.assertEqual(data_a["choice"], "yes")
            self.assertEqual(data_a["index"], 1)
        finally:
            for p in (p_a, p_b):
                if p.poll() is None:
                    p.kill()
                    p.wait()

    def test_ask_timeout_posts_expired_marker_and_clears_card(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        env = {**os.environ, "BOARD_HUMAN": "human"}
        r = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "ask", "@human", "Timeout?", "--as", "alice", "--timeout", "0.3"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r.returncode, 124)
        self.assertIn("timed out", r.stderr)
        msgs = self.store.read_messages(limit=10, channel="general")
        self.assertTrue(any(m["kind"] == "ask_expired" for m in msgs))
        self.assertEqual(self.store.list_open_attentions(channel="general"), [])

    def test_spoofing_human_handle_rejected_outside_tui(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        clean_env = {k: v for k, v in os.environ.items() if k != "BOARD_HUMAN_KEY"}
        clean_env["BOARD_HUMAN"] = "human"
        clean_env["BOARD_HUMAN_KEY"] = "real-secret"

        bad = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "post", "fake", "--as", "human", "--no-dispatch"],
            capture_output=True, text=True, env={**clean_env, "BOARD_HUMAN_KEY": ""},
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("reserved human handle", bad.stderr)

        # Note: empty BOARD_HUMAN_KEY still allows if no key is configured? Let's verify key-set mismatch too
        # Also test wrong key when BOARD_HUMAN_KEY is required by cmd_post
        bad2 = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "ask", "@alice", "hi", "--as", "human", "--timeout", "0.1"],
            capture_output=True, text=True, env={**clean_env, "BOARD_HUMAN_KEY": ""},
        )
        self.assertEqual(bad2.returncode, 1)
        self.assertIn("reserved human handle", bad2.stderr)

        ok = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "post", "legit", "--as", "human", "--no-dispatch"],
            capture_output=True, text=True, env=clean_env,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_standalone_desktop_notify_called(self) -> None:
        dispatcher = board.Dispatcher(self.store, board.StandaloneDriver(), True, str(self.db_file))
        msg = self.store.post_message(sender="alice", body="@human please review", channel="general")
        with patch.object(board, "notify_desktop") as mock_notify:
            res = dispatcher.dispatch_message(msg)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["status"], "attention")
        mock_notify.assert_called_once()

    def test_watch_and_wait_channel_filtering(self) -> None:
        self.store.create_channel("ops")
        self.store.post_message(sender="alice", body="general msg", channel="general")
        self.store.post_message(sender="alice", body="ops msg", channel="ops")

        ns_watch = board.argparse.Namespace(channel="ops", limit=10, once=True)
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = board.cmd_watch(self.store, ns_watch)
        self.assertEqual(rc, 0)
        self.assertIn("ops msg", buf.getvalue())
        self.assertNotIn("general msg", buf.getvalue())

        # wait -c ops should ignore #general and catch #ops
        def _post_later() -> None:
            time.sleep(0.1)
            self.store.post_message(sender="alice", body="@worker in general", channel="general")
            time.sleep(0.1)
            self.store.post_message(sender="alice", body="@worker in ops", channel="ops")

        self.store.register_member("worker")
        t = threading.Thread(target=_post_later, daemon=True)
        t.start()
        ns_wait = board.argparse.Namespace(
            channel="ops", for_name="worker", grep=None, ignore_case=False,
            unread=False, since=None, interval=0.05, timeout=2.0, json=True,
        )
        wbuf = io.StringIO()
        with patch("sys.stdout", wbuf):
            wrc = board.cmd_wait(self.store, ns_wait)
        t.join(timeout=2)
        self.assertEqual(wrc, 0)
        matched = json.loads(wbuf.getvalue())
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["channel"], "ops")

    def test_per_channel_unread_cursor_and_unknown_for(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        self.store.register_member("worker")
        self.store.create_channel("ops")
        self.store.post_message(sender="alice", body="gen 1", channel="general")
        self.store.post_message(sender="alice", body="ops 1", channel="ops")

        r_ops = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "read", "--unread", "-c", "ops", "--for", "worker", "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_ops.returncode, 0, r_ops.stderr)
        self.assertEqual(len(json.loads(r_ops.stdout)), 1)

        # #general must still be unread for worker!
        r_gen = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "read", "--unread", "-c", "general", "--for", "worker", "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_gen.returncode, 0, r_gen.stderr)
        gen_msgs = json.loads(r_gen.stdout)
        self.assertEqual(len(gen_msgs), 1)
        self.assertEqual(gen_msgs[0]["body"], "gen 1")

        # Unknown --for must fail with exit 1
        r_bad = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "read", "--unread", "--for", "ghost"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_bad.returncode, 1)
        self.assertIn("unknown member", r_bad.stderr)

    def test_unknown_at_tokens_ignored_and_control_chars_stripped(self) -> None:
        # Fake enabled driver returning no live agents
        class _FakeDriver(board.PaneDriver):
            name = "fake"
            enabled = True

            def agent_list(self):
                return []

        dispatcher = board.Dispatcher(self.store, _FakeDriver(), True, str(self.db_file))
        msg = self.store.post_message(
            sender="alice",
            body="check @param and @decorator\x1b[31m red\x1b[0m\nline2",
            channel="general",
        )
        self.assertNotIn("\x1b", msg["body"])
        self.assertIn("\nline2", msg["body"])
        deliveries = dispatcher.dispatch_message(msg)
        self.assertEqual(deliveries, [])
        self.assertEqual(self.store.list_deliveries(include_all=True), [])

    def test_cli_post_stdin_whoami_and_doctor(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        r_dash = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "post", "-", "--as", "alice", "--no-dispatch"],
            input="line one\nline two\n", capture_output=True, text=True,
        )
        self.assertEqual(r_dash.returncode, 0, r_dash.stderr)

        r_stdin = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "post", "--stdin", "--as", "alice", "--no-dispatch"],
            input="via flag\n", capture_output=True, text=True,
        )
        self.assertEqual(r_stdin.returncode, 0, r_stdin.stderr)

        msgs = self.store.read_messages(limit=10, channel="general")
        bodies = [m["body"] for m in msgs]
        self.assertIn("line one\nline two\n", bodies)
        self.assertIn("via flag\n", bodies)

        r_who = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "whoami", "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_who.returncode, 0, r_who.stderr)
        who = json.loads(r_who.stdout)
        self.assertEqual(who["board"], "test")
        self.assertIn("driver", who)

        r_doc = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "doctor", "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_doc.returncode, 0, r_doc.stderr)
        doc = json.loads(r_doc.stdout)
        self.assertIn("db", doc)
        self.assertGreaterEqual(doc["db"]["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()
