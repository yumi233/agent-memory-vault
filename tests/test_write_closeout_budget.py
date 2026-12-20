from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_write as write_gateway


class _FakeProcess:
    pid = 4242
    returncode = 0

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.timeouts.append(float(timeout or 0))
        return json.dumps({"status": "ok"}), ""


class CloseoutBudgetTests(unittest.TestCase):
    def run_closeout(self, timeout_seconds: float) -> tuple[list[str], list[float]]:
        process = _FakeProcess()
        commands: list[list[str]] = []

        def fake_popen(command: list[str], **_kwargs: object) -> _FakeProcess:
            commands.append(list(command))
            return process

        with (
            mock.patch.object(write_gateway.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(write_gateway, "_posix_process_group_may_exist", return_value=False),
        ):
            write_gateway._run_closeout(raw_session_id="budget-session", timeout_seconds=timeout_seconds)
        return commands[0], process.timeouts

    def test_lock_wait_does_not_eat_into_the_closeout_budget(self) -> None:
        # 2026-11-29 review: with a 240 s lock wait inside a 300 s deadline a
        # child that got the lock late had 60 s left and could be killed
        # mid-commit.  The wait is now granted on top of the budget.
        command, timeouts = self.run_closeout(300)
        lock_wait = float(command[command.index("--lock-timeout") + 1])
        self.assertEqual(lock_wait, write_gateway.CLOSEOUT_LOCK_WAIT_MAX_SECONDS)
        self.assertEqual(timeouts, [300 + lock_wait])

    def test_short_budget_bounds_the_lock_wait(self) -> None:
        # A short budget (tests, explicit callers) waits no longer than the
        # budget itself, so the total stays bounded by twice the budget.
        command, timeouts = self.run_closeout(45)
        lock_wait = float(command[command.index("--lock-timeout") + 1])
        self.assertEqual(lock_wait, 45)
        self.assertEqual(timeouts, [45 + 45])
        command, timeouts = self.run_closeout(1)
        self.assertEqual(float(command[command.index("--lock-timeout") + 1]), 1)
        self.assertEqual(timeouts, [2])


if __name__ == "__main__":
    unittest.main()
