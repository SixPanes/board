"""Headless TUI tests for crashers (/r, EditViewerTUI mouse), channel-matched HITL queue, and default sender."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import board  # noqa: E402


class TestTuiHeadless(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_file = self.state_dir / "board.db"
        self.store = board.BoardStore(self.state_dir, self.db_file, board_name="test")
        self.driver = board.StandaloneDriver()
        self.dispatcher = board.Dispatcher(self.store, self.driver, True, str(self.db_file))
        self.theme = {"header": 0, "border": 0, "warn": 0, "err": 0, "ok": 0, "muted": 0, "accent": 0}

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_tui_defaults_to_first_human_handle(self) -> None:
        old = os.environ.get("BOARD_HUMAN")
        try:
            os.environ["BOARD_HUMAN"] = "operator, human"
            tui = board.BoardTUI(self.store, self.dispatcher, self.driver, self.theme, "test")
            self.assertEqual(tui.sender, "operator")
        finally:
            if old is None:
                os.environ.pop("BOARD_HUMAN", None)
            else:
                os.environ["BOARD_HUMAN"] = old

    def test_handle_slash_r_and_reply_variants_no_nameerror(self) -> None:
        tui = board.BoardTUI(self.store, self.dispatcher, self.driver, self.theme, "test", sender="human")
        stdscr = MagicMock()

        ask1 = self.store.post_message(
            sender="worker",
            body="@human Deploy now? [choices: yes | no]",
            kind="ask",
            channel="general",
            meta={"choices": ["yes", "no"]},
        )
        self.assertTrue(tui._handle_slash(stdscr, "/r"))
        msgs1 = self.store.read_messages(limit=10, since_id=ask1["id"], channel="general")
        self.assertEqual(len(msgs1), 1)
        self.assertEqual(msgs1[0]["kind"], "hitl_reply")
        self.assertEqual(msgs1[0]["reply_to"], ask1["id"])
        self.assertIn("ack", msgs1[0]["body"])

        ask2 = self.store.post_message(
            sender="worker",
            body="@human Reason?",
            kind="ask",
            channel="general",
        )
        self.assertTrue(tui._handle_slash(stdscr, "/r looks good to ship"))
        msgs2 = self.store.read_messages(limit=10, since_id=ask2["id"], channel="general")
        self.assertEqual(len(msgs2), 1)
        self.assertEqual(msgs2[0]["reply_to"], ask2["id"])
        self.assertIn("looks good to ship", msgs2[0]["body"])

    def test_channel_matched_queue_and_persisted_dismiss(self) -> None:
        tui = board.BoardTUI(self.store, self.dispatcher, self.driver, self.theme, "test", sender="human")
        stdscr = MagicMock()

        ask_gen = self.store.post_message(
            sender="alice",
            body="@human Pick A or B [choices: alpha | beta]",
            kind="ask",
            channel="general",
            meta={"choices": ["alpha", "beta"]},
        )
        ask_ops = self.store.post_message(
            sender="bob",
            body="@human Restart service? [choices: yes | no]",
            kind="ask",
            channel="ops",
            meta={"choices": ["yes", "no"]},
        )

        # While viewing #general, /1 must answer #general ask, not #ops ask
        tui.active_channel = "general"
        self.assertTrue(tui._handle_slash(stdscr, "/1"))
        gen_replies = [m for m in self.store.read_messages(channel="general") if m.get("reply_to") == ask_gen["id"]]
        ops_replies = [m for m in self.store.read_messages(channel="ops") if m.get("reply_to") == ask_ops["id"]]
        self.assertEqual(len(gen_replies), 1)
        self.assertIn("alpha", gen_replies[0]["body"])
        self.assertEqual(len(ops_replies), 0)

        # Switch to #ops and dismiss with /ok; must persist across fresh BoardTUI instances
        tui.active_channel = "ops"
        self.assertTrue(tui._handle_slash(stdscr, "/ok"))
        tui2 = board.BoardTUI(self.store, self.dispatcher, self.driver, self.theme, "test", sender="human")
        tui2.active_channel = "ops"
        self.assertEqual(tui2._open_attentions(), [])

    def test_edit_viewer_tui_mouse_wheel_no_crash(self) -> None:
        self.store.post_message(sender="alice", body="m1", channel="general")
        self.store.post_message(sender="alice", body="m2", channel="general")
        self.store.post_message(sender="alice", body="m3", channel="general")
        self.store.post_message(sender="alice", body="m4", channel="general")

        viewer = board.EditViewerTUI(self.store, self.dispatcher, self.theme)
        stdscr = MagicMock()
        stdscr.getmaxyx.return_value = (24, 80)
        stdscr.getch.side_effect = [
            board.curses.KEY_MOUSE,
            board.curses.KEY_MOUSE,
            ord("q"),
        ]
        mouse_events = [
            (0, 0, 0, 0, getattr(board.curses, "BUTTON5_PRESSED", 0)),
            (0, 0, 0, 0, getattr(board.curses, "BUTTON4_PRESSED", 0)),
        ]
        with patch.object(board.curses, "getmouse", side_effect=mouse_events):
            viewer.run(stdscr)
        self.assertGreaterEqual(viewer.cursor, 0)


if __name__ == "__main__":
    unittest.main()
