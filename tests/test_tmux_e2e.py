import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOARD_PY = ROOT / "board.py"


@unittest.skipUnless(shutil.which("tmux"), "tmux binary not available")
class TmuxE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.socket = f"board_e2e_{os.getpid()}_{int(time.time() * 1000)}"
        self.session = "e2e"

        proc = subprocess.run(
            ["tmux", "-L", self.socket, "new-session", "-d", "-s", self.session, "-x", "120", "-y", "40", "cat"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            self.skipTest(f"tmux new-session failed: {proc.stderr.strip()}")

        info = subprocess.run(
            ["tmux", "-L", self.socket, "display-message", "-p", "#{socket_path},#{pid},0\t#{pane_id}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        tmux_env, self.pane_id = info.split("\t", 1)

        self.env = os.environ.copy()
        self.env["TMUX"] = tmux_env
        self.env["TMUX_PANE"] = self.pane_id
        self.env["BOARD_STATE_DIR"] = str(self.state_dir)
        self.env["BOARD_PANE_DRIVER"] = "tmux"
        self.env["BOARD_HUMAN"] = "user"

    def tearDown(self) -> None:
        subprocess.run(
            ["tmux", "-L", self.socket, "kill-server"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.tmp.cleanup()

    def _run_board(self, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(BOARD_PY), "--pane-driver", "tmux", *args],
            env=self.env,
            cwd=str(self.root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _capture_pane(self, pane_id: str) -> str:
        proc = subprocess.run(
            ["tmux", "-L", self.socket, "capture-pane", "-p", "-t", pane_id, "-S", "-40"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        return proc.stdout

    def test_register_and_deliver_to_real_tmux_pane(self) -> None:
        subprocess.run(
            ["tmux", "-L", self.socket, "select-pane", "-t", self.pane_id, "-T", "worker"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        reg = self._run_board("register", "worker", "--pane", self.pane_id)
        self.assertEqual(reg.returncode, 0, reg.stderr)

        post = self._run_board("post", "@worker hello from real tmux e2e", "--as", "sender")
        self.assertEqual(post.returncode, 0, post.stderr)

        deadline = time.time() + 4.0
        captured = ""
        while time.time() < deadline:
            captured = self._capture_pane(self.pane_id)
            if "hello from real tmux e2e" in captured:
                break
            time.sleep(0.1)

        self.assertIn("hello from real tmux e2e", captured, f"post.stdout={post.stdout!r} post.stderr={post.stderr!r}")

    def test_dock_splits_real_tmux_session(self) -> None:
        dock = self._run_board("dock", "--no-focus", "--ratio", "0.3")
        self.assertEqual(dock.returncode, 0, dock.stderr)

        panes = subprocess.run(
            ["tmux", "-L", self.socket, "list-panes", "-t", self.session, "-F", "#{pane_id}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip().splitlines()
        self.assertEqual(len(panes), 2, f"Expected 2 panes after dock, got: {panes}")


if __name__ == "__main__":
    unittest.main()
