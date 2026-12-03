"""PTY resize (1x1..large + SIGWINCH) and key-handling tests for board TUI."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _drain(fd: int, duration: float = 0.25) -> bytes:
    out = bytearray()
    end = time.monotonic() + duration
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.05)
        if not r:
            continue
        try:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            out.extend(chunk)
        except OSError:
            break
    return bytes(out)


class TestBoardTuiPty(unittest.TestCase):
    def test_pty_resize_sweep_and_quit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "board.db"
            board_py = str(REPO_ROOT / "board.py")
            master, slave = pty.openpty()
            _set_winsize(slave, 1, 1)
            env = {
                **os.environ,
                "TERM": "xterm-256color",
                "BOARD_PANE_DRIVER": "standalone",
            }
            proc = subprocess.Popen(
                [sys.executable, board_py, "--db", str(db_file), "ui"],
                stdin=slave, stdout=slave, stderr=slave,
                env=env, start_new_session=True,
            )
            os.close(slave)
            buf = bytearray()
            try:
                buf.extend(_drain(master, 0.35))
                for rows, cols in [(10, 30), (30, 110), (1, 1), (24, 80)]:
                    _set_winsize(master, rows, cols)
                    os.killpg(proc.pid, signal.SIGWINCH)
                    buf.extend(_drain(master, 0.2))

                os.write(master, b"\x12")  # Ctrl-R roster toggle
                buf.extend(_drain(master, 0.15))
                os.write(master, b"/quit\r")
                buf.extend(_drain(master, 0.3))
                rc = proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                os.close(master)

            text = buf.decode("utf-8", errors="replace")
            self.assertEqual(rc, 0, f"TUI exited {rc}: {text[-400:]}")
            self.assertNotIn("Traceback", text)
            self.assertIn("board register", text)
            self.assertIn("/help", text)

    def test_narrow_pty_esc_single_key_and_ctrl_q(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "board.db"
            board_py = str(REPO_ROOT / "board.py")
            env = {
                **os.environ,
                "TERM": "xterm-256color",
                "BOARD_PANE_DRIVER": "standalone",
                "BOARD_HUMAN": "human",
            }
            # Seed a pending ask before launching narrow TUI (w=60 < 90)
            sys.path.insert(0, str(REPO_ROOT))
            import board

            store = board.BoardStore(Path(tmp), db_file)
            store.post_message(
                sender="alice",
                body="@human Ship? [choices: yes | no]",
                kind="ask",
                channel="general",
                meta={"choices": ["yes", "no"]},
            )
            store.close()
            master, slave = pty.openpty()
            _set_winsize(slave, 20, 60)
            proc = subprocess.Popen(
                [sys.executable, board_py, "--db", str(db_file), "ui"],
                stdin=slave, stdout=slave, stderr=slave,
                env=env, start_new_session=True,
            )
            os.close(slave)
            buf = bytearray()
            try:
                buf.extend(_drain(master, 0.35))
                os.write(master, b"\x1b")  # Esc on empty input must NOT quit
                buf.extend(_drain(master, 0.25))
                self.assertIsNone(proc.poll(), "Esc on empty input should not quit TUI")
                os.write(master, b"1")     # Single-key 1 answers pending ask
                buf.extend(_drain(master, 0.25))
                os.write(master, b"\x11")  # Ctrl-Q quits cleanly
                buf.extend(_drain(master, 0.3))
                rc = proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                os.close(master)

            text = buf.decode("utf-8", errors="replace")
            self.assertEqual(rc, 0, f"Narrow TUI exited {rc}: {text[-400:]}")
            self.assertNotIn("Traceback", text)


if __name__ == "__main__":
    unittest.main()
