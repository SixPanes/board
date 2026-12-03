"""Security tests for board serve (always-token, CSRF, Content-Type, Host/Origin) and StoreAPI/RemoteBoardStore parity."""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import board  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(port: int, token: str) -> board.RemoteBoardStore:
    remote = board.RemoteBoardStore(f"http://127.0.0.1:{port}", token=token, board_name="test")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            if remote._req("GET", "/v1/health").get("ok"):
                return remote
        except Exception:
            time.sleep(0.05)
    raise AssertionError("board serve did not become ready")


def _http_raw(url: str, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


class TestServeAndParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_file = self.state_dir / "board.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_serve_loopback_auto_token_and_csrf_hardening(self) -> None:
        board_py = str(REPO_ROOT / "board.py")
        port = _free_port()
        env = {k: v for k, v in os.environ.items() if k != "BOARD_TOKEN"}
        proc = subprocess.Popen(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "serve", "--bind", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        )
        try:
            tok_file = self.state_dir / "serve.token"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not tok_file.is_file():
                time.sleep(0.05)
            self.assertTrue(tok_file.is_file(), "loopback serve must auto-generate serve.token")
            mode = stat.S_IMODE(tok_file.stat().st_mode)
            self.assertEqual(mode, 0o600)
            token = tok_file.read_text(encoding="utf-8").strip()
            self.assertTrue(len(token) >= 20)

            _wait_ready(port, token)
            base = f"http://127.0.0.1:{port}"

            # 1. Missing token -> 401
            code, _ = _http_raw(f"{base}/v1/post", "POST", {"Content-Type": "application/json"}, b'{"sender":"a","body":"hi"}')
            self.assertEqual(code, 401)

            # 2. Missing/wrong Content-Type -> 415
            code, _ = _http_raw(
                f"{base}/v1/post", "POST",
                {"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
                b'{"sender":"a","body":"hi"}',
            )
            self.assertEqual(code, 415)

            # 3. Cross-origin CSRF -> 403
            code, _ = _http_raw(
                f"{base}/v1/post", "POST",
                {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Origin": "https://evil.example"},
                b'{"sender":"a","body":"hi"}',
            )
            self.assertEqual(code, 403)

            # 4. Spoofed --as human from remote -> 403
            code, _ = _http_raw(
                f"{base}/v1/post", "POST",
                {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                b'{"sender":"human","body":"spoof"}',
            )
            self.assertEqual(code, 403)

            # 5. Bad query param -> structured 400 JSON error (not dropped connection)
            code, err_obj = _http_raw(
                f"{base}/v1/read?limit=notanint", "GET",
                {"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(code, 400)
            self.assertIn("error", err_obj)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_store_api_protocol_and_remote_parity(self) -> None:
        # Static signature parity check against StoreAPI Protocol
        proto_methods = [
            name for name, obj in board.StoreAPI.__dict__.items()
            if callable(obj) and not name.startswith("_")
        ]
        for name in proto_methods:
            self.assertTrue(hasattr(board.BoardStore, name), f"BoardStore missing {name}")
            self.assertTrue(hasattr(board.RemoteBoardStore, name), f"RemoteBoardStore missing {name}")
            sig_local = list(inspect.signature(getattr(board.BoardStore, name)).parameters)
            sig_remote = list(inspect.signature(getattr(board.RemoteBoardStore, name)).parameters)
            self.assertEqual(sig_local, sig_remote, f"Signature mismatch for {name}: {sig_local} vs {sig_remote}")

        # End-to-end RemoteBoardStore parity against live board serve
        board_py = str(REPO_ROOT / "board.py")
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, board_py, "--db", str(self.db_file), "--board", "test", "serve", "--bind", "127.0.0.1", "--port", str(port), "--token", "tok-parity"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            remote = _wait_ready(port, "tok-parity")
            m_rec = remote.register_member("worker-r", pane_id="%9", agent_kind="agent", role="tester", cwd="/tmp", session_id="s1", status="idle")
            self.assertEqual(m_rec["agent_kind"], "agent")
            self.assertEqual(remote.get_member("worker-r")["session_id"], "s1")
            remote.update_member_status("worker-r", "busy")
            self.assertEqual(remote.get_member("worker-r")["status"], "busy")

            remote.create_channel("ops", "Ops channel")
            remote.subscribe_channel("ops", "worker-r")
            self.assertIn("worker-r", remote.list_channel_subs("ops"))

            msg = remote.post_message(sender="worker-r", body="remote secret-msg", channel="ops")
            self.assertIsNotNone(remote.latest_channel_ts("ops"))
            self.assertEqual(remote.get_message(msg["id"])["body"], "remote secret-msg")

            edited = remote.edit_message(msg["id"], "remote edited-msg")
            self.assertEqual(edited["body"], "remote edited-msg")

            remote.advance_last_read("worker-r", msg["id"], channel="ops")
            self.assertEqual(remote.get_last_read("worker-r", channel="ops"), msg["id"])
            self.assertEqual(remote.get_last_read("worker-r", channel="general"), 0)

            self.assertTrue(remote.board_has_activity("test"))
            self.assertIsInstance(remote.data_version(), int)
            self.assertTrue(remote.delete_message(msg["id"]))
            self.assertIsNone(remote.get_message(msg["id"]))

            # Scrubbed from events.jsonl on delete
            events_file = self.state_dir / "events.jsonl"
            if events_file.is_file():
                self.assertNotIn("remote edited-msg", events_file.read_text(encoding="utf-8"))

            self.assertTrue(remote.unsubscribe_channel("ops", "worker-r"))
            self.assertTrue(remote.unregister_member("worker-r"))
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
