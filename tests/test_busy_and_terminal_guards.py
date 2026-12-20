from __future__ import annotations

import os
import pty
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_closeout as closeout
import agent_memory_confirmation_capability as capability
import agent_memory_env as runtime_env
import agent_memory_write as write_gateway


class _TerminalStdin:
    def isatty(self) -> bool:
        return True

    @property
    def buffer(self):  # pragma: no cover - reaching this is the bug
        raise AssertionError("a terminal stdin must not be read")


class TerminalStdinTests(unittest.TestCase):
    def test_write_list_uses_default_request_on_terminal(self) -> None:
        with mock.patch.object(write_gateway.sys, "stdin", _TerminalStdin()):
            self.assertEqual(
                write_gateway._read_request("list"),
                {"schema_version": write_gateway.SCHEMA_VERSION},
            )

    def test_other_write_actions_fail_fast_with_the_piped_form(self) -> None:
        for action in ("status", "prepare", "apply", "cancel", "read-target"):
            with self.subTest(action=action):
                with mock.patch.object(write_gateway.sys, "stdin", _TerminalStdin()):
                    with self.assertRaises(write_gateway.MemoryWriteError) as caught:
                        write_gateway._read_request(action)
                self.assertEqual(caught.exception.reason_code, "REQUEST_INVALID")
                self.assertIn("echo", caught.exception.safe_message)
                self.assertIn("schema_version", caught.exception.safe_message)

    def test_piped_requests_are_still_parsed(self) -> None:
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b'{"schema_version":%d}' % write_gateway.SCHEMA_VERSION)
        os.close(write_fd)
        with os.fdopen(read_fd, "r") as piped:
            with mock.patch.object(write_gateway.sys, "stdin", piped):
                self.assertEqual(
                    write_gateway._read_request("list"),
                    {"schema_version": write_gateway.SCHEMA_VERSION},
                )

    def test_capability_issue_refuses_terminal_stdin(self) -> None:
        with mock.patch.object(capability.sys, "stdin", _TerminalStdin()):
            with self.assertRaises(Exception) as caught:
                capability._read_stdin_request()
        self.assertIn("CONFIRMATION_CAPABILITY_REQUEST_INVALID", repr(caught.exception) + str(getattr(caught.exception, "reason_code", "")))

    def test_search_query_stdin_exits_instead_of_waiting_on_a_terminal(self) -> None:
        primary, secondary = pty.openpty()
        try:
            started = time.monotonic()
            completed = subprocess.run(
                [sys.executable, str(SCRIPTS / "agent_memory_search.py"), "--query-stdin", "--json"],
                stdin=secondary,
                capture_output=True,
                timeout=20,
                check=False,
            )
            elapsed = time.monotonic() - started
        finally:
            os.close(secondary)
            os.close(primary)
        self.assertEqual(completed.returncode, 2)
        self.assertIn(b"--query-stdin reads the query from standard input", completed.stderr)
        self.assertLess(elapsed, 20)


def _status(*, ready: bool, state_reason: str = "", detail: str = "", path: str = "", hook_ok: bool = True) -> dict:
    return {
        "ready": ready,
        "phase": "ready",
        "managed": True,
        "reason_code": "" if ready else (state_reason or "HOST_HOOK_ATTESTATION_MISMATCH"),
        "runtime_integrity": {"ok": True},
        "config_integrity": {"ok": True},
        "host_hook_integrity": {"ok": hook_ok},
        "state": {"ok": ready, "reason_code": state_reason, "detail": detail, "path": path},
    }


class StateSnapshotBusyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "state.sqlite"
        self.db.write_bytes(b"")
        self.wal = Path(f"{self.db}-wal")

    def busy(self) -> dict:
        return _status(
            ready=False,
            state_reason="RUNTIME_STATE_UNREADABLE",
            detail="StateSecurityError",
            path=str(self.db),
        )

    def test_brief_peer_write_is_absorbed_by_retry(self) -> None:
        self.wal.write_bytes(b"x" * 4096)
        sequence = [self.busy(), self.busy(), _status(ready=True)]
        with (
            mock.patch.object(runtime_env, "runtime_transition_status", side_effect=sequence) as status,
            mock.patch.object(runtime_env.time, "sleep") as sleep,
        ):
            result = runtime_env.assert_runtime_ready("write", side_effect_free_state=True)
        self.assertTrue(result["ready"])
        self.assertEqual(status.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_lasting_wal_frames_report_busy_not_migration(self) -> None:
        self.wal.write_bytes(b"x" * 4096)
        with (
            mock.patch.object(runtime_env, "runtime_transition_status", return_value=self.busy()),
            mock.patch.object(runtime_env.time, "sleep") as sleep,
        ):
            with self.assertRaises(runtime_env.RuntimeStateBusyError) as caught:
                runtime_env.assert_runtime_ready("write", side_effect_free_state=True)
        self.assertIn("STATE_SNAPSHOT_BUSY", str(caught.exception))
        self.assertNotIn("run memoryctl migrate", str(caught.exception))
        self.assertIsInstance(caught.exception, runtime_env.RuntimeTransitionError)
        self.assertEqual(sleep.call_count, len(runtime_env.STATE_SNAPSHOT_BUSY_RETRY_DELAYS))

    def test_unreadable_state_without_wal_frames_stays_a_transition_error(self) -> None:
        self.wal.write_bytes(b"")
        with (
            mock.patch.object(runtime_env, "runtime_transition_status", return_value=self.busy()),
            mock.patch.object(runtime_env.time, "sleep"),
        ):
            with self.assertRaises(runtime_env.RuntimeTransitionError) as caught:
                runtime_env.assert_runtime_ready("write", side_effect_free_state=True)
        self.assertNotIsInstance(caught.exception, runtime_env.RuntimeStateBusyError)

    def test_real_integrity_failures_are_not_retried(self) -> None:
        self.wal.write_bytes(b"x" * 4096)
        locked = _status(ready=False, hook_ok=False)
        with (
            mock.patch.object(runtime_env, "runtime_transition_status", return_value=locked) as status,
            mock.patch.object(runtime_env.time, "sleep") as sleep,
        ):
            with self.assertRaises(runtime_env.RuntimeTransitionError) as caught:
                runtime_env.assert_runtime_ready("write", side_effect_free_state=True)
        self.assertNotIsInstance(caught.exception, runtime_env.RuntimeStateBusyError)
        self.assertEqual(status.call_count, 1)
        sleep.assert_not_called()

    def test_normal_reads_do_not_retry(self) -> None:
        self.wal.write_bytes(b"x" * 4096)
        with (
            mock.patch.object(runtime_env, "runtime_transition_status", return_value=self.busy()) as status,
            mock.patch.object(runtime_env.time, "sleep") as sleep,
        ):
            with self.assertRaises(runtime_env.RuntimeTransitionError) as caught:
                runtime_env.assert_runtime_ready("write")
        self.assertNotIsInstance(caught.exception, runtime_env.RuntimeStateBusyError)
        self.assertEqual(status.call_count, 1)
        sleep.assert_not_called()


class ReconcileBusyRetryTests(unittest.TestCase):
    def test_busy_worker_is_retried_until_it_answers(self) -> None:
        answers = [
            ([], ["zvec search failed: WORKER_BUSY"]),
            ([{"rel_path": "项目/a.md"}], []),
        ]
        sleeps: list[float] = []
        with mock.patch.object(closeout, "search_memory", side_effect=answers) as search:
            rows, warnings, _status = closeout.search_memory_retrying_busy("q", sleep=sleeps.append, limit=8)
        self.assertEqual(rows, [{"rel_path": "项目/a.md"}])
        self.assertEqual(warnings, [])
        self.assertEqual(search.call_count, 2)
        self.assertEqual(sleeps, [closeout.RECONCILE_BUSY_RETRY_DELAYS[0]])
        search.assert_called_with("q", limit=8)

    def test_retry_is_bounded(self) -> None:
        busy = ([], ["zvec search failed: WORKER_BUSY"])
        sleeps: list[float] = []
        with mock.patch.object(closeout, "search_memory", return_value=busy) as search:
            _rows, warnings, _status = closeout.search_memory_retrying_busy("q", sleep=sleeps.append)
        self.assertEqual(warnings, busy[1])
        self.assertEqual(search.call_count, len(closeout.RECONCILE_BUSY_RETRY_DELAYS) + 1)
        self.assertLessEqual(sum(sleeps), 30)

    def test_timeouts_and_other_failures_are_not_retried(self) -> None:
        for warning in ("zvec search timed out after 20s", "search failed: 1", "zvec returned invalid result shape"):
            with self.subTest(warning=warning):
                sleeps: list[float] = []
                with mock.patch.object(closeout, "search_memory", return_value=([], [warning])) as search:
                    closeout.search_memory_retrying_busy("q", sleep=sleeps.append)
                self.assertEqual(search.call_count, 1)
                self.assertEqual(sleeps, [])


class RetryableCodesAreExplainedTests(unittest.TestCase):
    def test_new_retryable_codes_have_recovery_guidance(self) -> None:
        import agent_memory_explain as explain

        for code in ("STATE_SNAPSHOT_BUSY", "OTHER_SESSION_CLOSEOUT_PENDING"):
            with self.subTest(code=code):
                detail = explain.EXPLANATIONS[code]
                self.assertTrue(detail.recovery)
                self.assertTrue(detail.forbidden)
        self.assertTrue(
            any("migrate" in item for item in explain.EXPLANATIONS["STATE_SNAPSHOT_BUSY"].forbidden)
        )


if __name__ == "__main__":
    unittest.main()
