"""PaneDriver (herdr, tmux, standalone) and Taildrop send/receive tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import board  # noqa: E402


def _make_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class TestDriversAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_file = self.root / "board.db"
        self.log_file = self.root / "driver.log"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_driver_auto_detection(self) -> None:
        old_env = os.environ.copy()
        try:
            os.environ.pop("BOARD_PANE_DRIVER", None)
            os.environ.pop("HERDR_ENV", None)
            os.environ.pop("TMUX", None)
            self.assertEqual(board.create_pane_driver().name, "standalone")

            os.environ["TMUX"] = "/tmp/tmux-1000/default,1,0"
            self.assertEqual(board.create_pane_driver().name, "tmux")

            os.environ["HERDR_ENV"] = "1"
            self.assertEqual(board.create_pane_driver().name, "herdr")
            self.assertEqual(board.create_pane_driver("standalone").name, "standalone")
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_herdr_driver_mock(self) -> None:
        herdr_bin = _make_exec(
            self.root / "herdr",
            f"""#!/usr/bin/env python3
import json, sys
with open({str(self.log_file)!r}, "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["agent", "list"]:
    print(json.dumps({{"result": {{"agents": [{{"name": "worker", "pane_id": "w1:p1", "agent_status": "idle", "cwd": "/tmp"}}]}}}}))
elif args[:2] == ["pane", "split"]:
    print(json.dumps({{"result": {{"pane": {{"pane_id": "w1:p2"}}}}}}))
elif args[:2] == ["agent", "read"]:
    print("line1\\nline2")
else:
    print(json.dumps({{"ok": True}}))
""",
        )
        old_env = os.environ.copy()
        try:
            os.environ["HERDR_ENV"] = "1"
            os.environ["HERDR_BIN"] = str(herdr_bin)
            drv = board.create_pane_driver("herdr")
            self.assertTrue(drv.enabled)
            agents = drv.agent_list()
            self.assertEqual(len(agents), 1)
            ok, err = drv.agent_prompt("worker", "ping")
            self.assertTrue(ok, err)
            ok_s, pid, _ = drv.pane_split("right", 0.4, str(self.root), False)
            self.assertTrue(ok_s)
            self.assertEqual(pid, "w1:p2")
            self.assertIn("agent prompt worker ping", self.log_file.read_text(encoding="utf-8"))
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_tmux_driver_mock(self) -> None:
        tmux_bin = _make_exec(
            self.root / "tmux",
            f"""#!/usr/bin/env python3
import sys
with open({str(self.log_file)!r}, "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[0] == "list-panes":
    print("%1\\tworker\\tclaude\\t/tmp/proj")
elif args[0] == "display-message" and "-p" in args:
    print("%1\\tworker\\tclaude\\t/tmp/proj")
elif args[0] == "split-window":
    print("%2")
elif args[0] == "capture-pane":
    print("captured output")
""",
        )
        old_env = os.environ.copy()
        try:
            os.environ["TMUX"] = "/tmp/tmux-1000/default,123,0"
            os.environ["TMUX_PANE"] = "%1"
            os.environ["TMUX_BIN"] = str(tmux_bin)
            drv = board.create_pane_driver("tmux")
            self.assertEqual(drv.name, "tmux")
            self.assertTrue(drv.enabled)
            self.assertEqual(drv.current_pane_id(), "%1")
            agents = drv.agent_list()
            self.assertEqual(agents[0]["pane_id"], "%1")
            self.assertEqual(agents[0]["name"], "worker")
            ok, _ = drv.agent_prompt("%1", "hello tmux")
            self.assertTrue(ok)
            ok_s, pid, _ = drv.pane_split("right", 0.35, str(self.root), False)
            self.assertTrue(ok_s)
            self.assertEqual(pid, "%2")
            ok_r, out_r = drv.agent_read("%1", 10)
            self.assertTrue(ok_r)
            self.assertEqual(out_r, "captured output")
            log_text = self.log_file.read_text(encoding="utf-8")
            self.assertIn("send-keys -t %1 -l hello tmux", log_text)
            self.assertIn("send-keys -t %1 Enter", log_text)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_tailscale_send_and_receive_mock(self) -> None:
        ts_bin = _make_exec(
            self.root / "tailscale",
            f"""#!/usr/bin/env python3
import sys
with open({str(self.log_file)!r}, "a") as f:
    f.write("tailscale " + " ".join(sys.argv[1:]) + "\\n")
print("ok")
""",
        )
        sample = self.root / "hello.txt"
        sample.write_text("hi", encoding="utf-8")
        dest = self.root / "recv"
        board_py = str(REPO_ROOT / "board.py")
        env = {**os.environ, "PATH": f"{self.root}:{os.environ.get('PATH', '')}"}

        r_send = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "send", "remote-box", str(sample), "--as", "alice", "--no-color"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r_send.returncode, 0, r_send.stderr)
        r_recv = subprocess.run(
            [sys.executable, board_py, "--db", str(self.db_file), "receive", "--dest", str(dest)],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r_recv.returncode, 0, r_recv.stderr)
        log_text = self.log_file.read_text(encoding="utf-8")
        self.assertIn(f"tailscale file cp {sample} remote-box:", log_text)
        self.assertIn(f"tailscale file get {dest}", log_text)


if __name__ == "__main__":
    unittest.main()
