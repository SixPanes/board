import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import board


class OfflineResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_path = self.state_dir / "board.db"
        self.store = board.BoardStore(self.state_dir, self.db_path, board_name="main")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_herdr_circuit_breaker_short_circuits_offline_machine(self) -> None:
        driver = board.HerdrDriver(force_enable=True)
        calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal calls
            calls += 1
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 2.0))

        with mock.patch("board.subprocess.run", side_effect=fake_run):
            rc1, _, err1 = driver._run(["agent", "list"], machine="offline-mac")
            t0 = time.monotonic()
            rc2, _, err2 = driver._run(["agent", "list"], machine="offline-mac")
            elapsed = time.monotonic() - t0

        self.assertNotEqual(rc1, 0)
        self.assertNotEqual(rc2, 0)
        self.assertEqual(calls, 1, "Second call should short-circuit without invoking subprocess")
        self.assertLess(elapsed, 0.1)
        self.assertTrue(err1)
        self.assertTrue(err2)

    def test_herdr_domain_error_does_not_trip_circuit(self) -> None:
        driver = board.HerdrDriver(force_enable=True)
        calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=1,
                stdout='{"error": "agent_blocked"}',
                stderr="",
            )

        with mock.patch("board.subprocess.run", side_effect=fake_run):
            rc1, _, _ = driver._run(["agent", "prompt"], machine="busy-mac")
            rc2, _, _ = driver._run(["agent", "prompt"], machine="busy-mac")

        self.assertNotEqual(rc1, 0)
        self.assertNotEqual(rc2, 0)
        self.assertEqual(calls, 2, "Domain error should not trip circuit breaker")

    def test_blocked_delivery_recovers_when_target_returns_idle(self) -> None:
        self.store.register_member("worker", pane_id="%1", status="blocked")
        msg = self.store.post_message("user", "@worker please resume", channel="general")
        did = self.store.create_delivery(msg["id"], "worker", status="blocked", last_error="target busy")

        driver = mock.MagicMock()
        driver.enabled = True
        driver.agent_list.return_value = [
            {"pane_id": "%1", "name": "worker", "agent": "claude", "agent_status": "idle"}
        ]
        driver.agent_prompt.return_value = (True, "")

        disp = board.Dispatcher(self.store, driver, local=True, db_path=self.db_path)
        disp.flush_once()

        driver.agent_prompt.assert_called_once()
        self.assertEqual([d for d in self.store.list_deliveries() if d["id"] == did], [])
        self.assertIsNotNone(msg["id"])


if __name__ == "__main__":
    unittest.main()
