import tempfile
import unittest
from pathlib import Path
from unittest import mock

import board


class DummyStdScr:
    def __init__(self, height: int = 32, width: int = 120) -> None:
        self.height = height
        self.width = width
        self.lines: dict[int, str] = {}

    def getmaxyx(self) -> tuple[int, int]:
        return (self.height, self.width)

    def erase(self) -> None:
        self.lines.clear()

    def clear(self) -> None:
        self.lines.clear()

    def refresh(self) -> None:
        pass

    def noutrefresh(self) -> None:
        pass

    def timeout(self, _ms: int) -> None:
        pass

    def keypad(self, _flag: bool) -> None:
        pass

    def addnstr(self, y: int, x: int, text: str, n: int, *_args) -> None:
        self.lines[y] = self.lines.get(y, "") + text[:n]

    def addstr(self, y: int, x: int, text: str, *_args) -> None:
        self.lines[y] = self.lines.get(y, "") + text

    def chgat(self, *_args) -> None:
        pass

    def move(self, _y: int, _x: int) -> None:
        pass


class Wave2BUXTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_path = self.state_dir / "board.db"
        self.store = board.BoardStore(self.state_dir, self.db_path, board_name="main")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _make_tui(self, width: int = 120, height: int = 32) -> board.BoardTUI:
        driver = mock.MagicMock()
        driver.enabled = False
        driver.name = "standalone"
        driver.agent_list.return_value = []
        disp = board.Dispatcher(self.store, driver, local=True, db_path=self.db_path)
        theme = mock.MagicMock()
        theme.name_palette = [0]
        tui = board.BoardTUI(
            self.store,
            disp,
            driver,
            theme,
            "main",
            sender="user",
        )
        tui.stdscr = DummyStdScr(height=height, width=width)
        return tui

    def test_default_handle_user_and_human_alias(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=False):
            handles = board.get_human_handles()
            self.assertIn("user", handles)
            self.assertIn("human", handles)

    def test_slash_commands_include_wave2b_ux(self) -> None:
        cmds = {c[0] for c in board.SLASH_COMMANDS}
        for expected in ("/settings", "/nick", "/channel", "/archive", "/clear"):
            self.assertIn(expected, cmds)

    def test_nick_and_channel_commands_in_tui(self) -> None:
        tui = self._make_tui()
        tui._handle_slash(tui.stdscr, "/nick alice")
        self.assertEqual(tui.sender, "alice")

        tui._handle_slash(tui.stdscr, "/channel ops")
        self.assertEqual(tui.active_channel, "ops")

    def test_settings_modal_opens_and_closes(self) -> None:
        tui = self._make_tui()
        tui._handle_slash(tui.stdscr, "/settings")

    def test_clear_and_archive_commands_in_tui(self) -> None:
        tui = self._make_tui()
        self.store.post_message("worker", "msg1", channel="general")
        self.store.post_message("worker", "msg2", channel="general")
        self.store.post_message("worker", "msg3", channel="general")

        tui._handle_slash(tui.stdscr, "/archive")
        jsonl_files = list(self.state_dir.rglob("*.jsonl"))
        db_backups = [p for p in self.state_dir.rglob("*.db") if p != self.db_path]
        self.assertTrue(jsonl_files, "Expected .jsonl archive")
        self.assertTrue(db_backups, "Expected .db sqlite backup")
        self.assertGreaterEqual(len(jsonl_files[0].read_text().splitlines()), 3)

        tui._handle_slash(tui.stdscr, "/clear")
        self.assertEqual(len(self.store.read_messages()), 3, "/clear without confirm must not delete")

        tui._handle_slash(tui.stdscr, "/clear confirm")
        self.assertEqual(len(self.store.read_messages()), 0, "/clear confirm must delete")

    def test_nick_rejects_empty_sanitized_handle(self) -> None:
        tui = self._make_tui()
        tui._handle_slash(tui.stdscr, "/nick @@@")
        self.assertEqual(tui.sender, "user")

    def test_sidebar_renders_queue_and_wrapped_attention_buttons(self) -> None:
        tui = self._make_tui(width=120, height=35)
        msg = self.store.post_message(
            "worker",
            "@user pick one",
            channel="general",
            kind="ask",
            meta={"choices": ["opt1", "opt2", "opt3", "opt4"]},
        )
        self.store.create_delivery(msg["id"], "worker", status="queued")
        with mock.patch("curses.has_colors", return_value=False):
            tui._draw(
                tui.stdscr,
                35,
                120,
                self.store.list_members(),
                self.store.read_messages(),
                self.store.list_open_attentions(),
            )
        rendered = "\n".join(tui.stdscr.lines.values())
        self.assertIn("QUEUE", rendered)
        self.assertIn("opt1", rendered)
        self.assertIn("opt4", rendered)


if __name__ == "__main__":
    unittest.main()
