from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_stop_hook import load_stop_hook


class StopUsageReminderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_stop_hook()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # macOS temporary roots can have an OS-provided symlink ancestor.
        self.root = Path(self.temp.name).resolve()
        self.pending = {
            "ok": True, "available": True, "total": 3,
            "task_id": hashlib.sha256(b"synthetic-task").hexdigest(),
            "candidate_fingerprint": hashlib.sha256(b"synthetic-batch").hexdigest(),
        }
        for target, name, value in (
            (self.module, "CONFIG_ROOT", self.root),
            (self.module, "STAMP_ROOT", self.root / "hooks"),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def claim(self) -> bool:
        return self.module.claim_usage_reminder(
            "codex", self.pending["task_id"], self.pending["candidate_fingerprint"],
        )

    def finish(self, actor: str = "codex", event: str = "stop-hook") -> int:
        return self.module.finish_success(
            actor=actor, raw_session_id="synthetic-session", protocol=actor,
            payload={}, event=event, non_blocking=event == "session-end",
        )

    def test_notice_is_once_private_and_contains_no_session_or_candidate_ids(self) -> None:
        output = io.StringIO()
        with (
            mock.patch.object(self.module.observability, "task_pending_dispositions", return_value=self.pending) as queried,
            mock.patch.object(self.module, "notify") as notified,
            contextlib.redirect_stderr(output),
        ):
            self.module.remind_usage_pending("codex", "synthetic-session")
            self.module.remind_usage_pending("codex", "synthetic-session")
        self.assertEqual(output.getvalue().count("non-blocking"), 1)
        self.assertIn("observe pending --json", output.getvalue())
        self.assertIn("unknown", output.getvalue())
        self.assertNotIn("synthetic-session", output.getvalue())
        self.assertNotIn(self.pending["task_id"], output.getvalue())
        queried.assert_called_with("codex", "synthetic-session", limit=1)
        notified.assert_not_called()
        stamps = list((self.root / "hooks").iterdir())
        self.assertEqual(len(stamps), 1)
        self.assertEqual(stamps[0].read_bytes(), b"")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(stamps[0].stat().st_mode), 0o600)

    def test_new_candidate_batch_can_remind_again(self) -> None:
        self.assertTrue(self.claim())
        self.assertFalse(self.claim())
        self.pending["candidate_fingerprint"] = hashlib.sha256(b"next-batch").hexdigest()
        self.assertTrue(self.claim())

    def test_concurrent_delivery_attempts_have_one_winner(self) -> None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.claim(), range(16)))
        self.assertEqual(sum(results), 1)

    def test_symlink_parent_is_not_followed(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "hooks").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.claim()
        self.assertEqual(list(outside.iterdir()), [])

    def test_untrusted_receipt_key_is_rejected(self) -> None:
        self.pending["task_id"] = "../untrusted"
        with self.assertRaises(ValueError):
            self.claim()
        self.assertFalse((self.root / "hooks").exists())

    def test_empty_or_unavailable_pending_never_creates_receipt(self) -> None:
        for result in ({**self.pending, "total": 0}, {"ok": False, "available": False, "total": None}):
            with mock.patch.object(self.module.observability, "task_pending_dispositions", return_value=result):
                self.module.remind_usage_pending("codex", "synthetic-session")
        self.assertFalse((self.root / "hooks").exists())

    def test_missing_identity_does_not_query_or_create_a_session(self) -> None:
        with mock.patch.object(self.module.observability, "task_pending_dispositions") as queried:
            self.module.remind_usage_pending("codex", "")
        queried.assert_not_called()

    def finish_with(
        self, actor: str, *, event: str = "stop-hook", payload: dict[str, object] | None = None,
    ) -> tuple[int, str, str, mock.Mock]:
        with (
            mock.patch.object(self.module, "env_value", return_value="enforce"),
            mock.patch.object(self.module.shadow_gate, "cutover_active", return_value=True),
            mock.patch.object(self.module.observability, "adopted_stale_without_verification", return_value=0),
            mock.patch.object(self.module.observability, "task_pending_dispositions", return_value=self.pending),
            mock.patch.object(self.module.observability, "record_task_completed") as completed,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.module._ANTIGRAVITY_STDOUT_WRITTEN = False
            code = self.module.finish_success(
                actor=actor, raw_session_id="synthetic-session", protocol=actor,
                payload=payload or {}, event=event, non_blocking=event == "session-end",
            )
        return code, stdout.getvalue(), stderr.getvalue(), completed

    def test_pending_use_continues_a_stop_once_per_batch(self) -> None:
        expected_code = {"claude": 0, "codex": 2, "antigravity": 0}
        for actor in ("claude", "codex", "antigravity"):
            payload = {"terminationReason": "NO_TOOL_CALL"} if actor == "antigravity" else {}
            with self.subTest(actor=actor):
                code, stdout, stderr, completed = self.finish_with(actor, payload=payload)
                self.assertEqual(code, expected_code[actor])
                completed.assert_not_called()
                delivered = stderr if actor == "codex" else stdout
                self.assertIn("observe pending --json", delivered)
                self.assertIn("rejected if you did not use it", delivered)
                self.assertNotIn("synthetic-session", delivered)
                self.assertNotIn(self.pending["task_id"], delivered)
                if actor == "claude":
                    self.assertEqual(json.loads(stdout)["decision"], "block")
                if actor == "antigravity":
                    self.assertEqual(json.loads(stdout)["decision"], "continue")
                # Same batch again: no second continuation, the task completes.
                code, stdout, stderr, completed = self.finish_with(actor, payload=payload)
                self.assertEqual(code, 0)
                self.assertEqual(stdout, "")
                completed.assert_called_once_with("synthetic-session", actor, value="success")

    def test_session_end_reentry_and_abnormal_turns_only_get_a_notice(self) -> None:
        cases = (
            ("claude", "session-end", {}),
            ("codex", "session-end", {}),
            ("claude", "stop-hook", {"stop_hook_active": True}),
            ("antigravity", "stop-hook", {"terminationReason": "NO_TOOL_CALL", "continuationActive": True}),
            ("antigravity", "stop-hook", {"terminationReason": "CANCELLED"}),
        )
        for index, (actor, event, payload) in enumerate(cases):
            self.pending["candidate_fingerprint"] = hashlib.sha256(f"batch-{index}".encode()).hexdigest()
            with self.subTest(actor=actor, event=event, payload=payload):
                code, stdout, stderr, completed = self.finish_with(actor, event=event, payload=payload)
                self.assertEqual(code, 0)
                self.assertEqual(stdout, "")
                self.assertIn("non-blocking", stderr)
                completed.assert_called_once_with("synthetic-session", actor, value="success")

    def test_host_pipe_failure_falls_back_to_completion(self) -> None:
        stream = mock.Mock()
        stream.write.side_effect = BrokenPipeError("synthetic closed host pipe")
        with (
            mock.patch.object(self.module, "env_value", return_value="shadow"),
            mock.patch.object(self.module.observability, "adopted_stale_without_verification", return_value=0),
            mock.patch.object(self.module.observability, "task_pending_dispositions", return_value=self.pending),
            mock.patch.object(self.module.sys, "stdout", stream),
            mock.patch.object(self.module.observability, "record_task_completed") as completed,
        ):
            self.assertEqual(self.finish("claude"), 0)
        completed.assert_called_once_with("synthetic-session", "claude", value="success")

    def test_reminder_read_or_receipt_failure_does_not_block_task(self) -> None:
        for error in (sqlite3.OperationalError("synthetic read failure"), OSError("synthetic disk failure")):
            with (
                mock.patch.object(self.module, "env_value", return_value="shadow"),
                mock.patch.object(self.module.observability, "adopted_stale_without_verification", return_value=0),
                mock.patch.object(self.module.observability, "task_pending_dispositions", side_effect=error),
                mock.patch.object(self.module.observability, "record_task_completed") as completed,
            ):
                self.assertEqual(self.finish(), 0)
                completed.assert_called_once()

    def test_stale_adoption_still_blocks_before_any_soft_reminder(self) -> None:
        with (
            mock.patch.object(self.module, "env_value", return_value="enforce"),
            mock.patch.object(self.module.shadow_gate, "cutover_active", return_value=True),
            mock.patch.object(self.module.observability, "adopted_stale_without_verification", return_value=1),
            mock.patch.object(self.module.observability, "task_pending_dispositions") as queried,
            mock.patch.object(self.module.observability, "record_task_completed") as completed,
            mock.patch.object(self.module, "notify"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(self.finish(), 2)
        queried.assert_not_called()
        completed.assert_not_called()

    def test_receipt_or_output_failure_does_not_escape_soft_notice(self) -> None:
        for destination in ("receipt", "write", "flush"):
            with self.subTest(destination=destination):
                stream = mock.Mock()
                if destination in {"write", "flush"}:
                    getattr(stream, destination).side_effect = BrokenPipeError("synthetic closed host pipe")
                with (
                    mock.patch.object(self.module, "env_value", return_value="shadow"),
                    mock.patch.object(self.module.observability, "adopted_stale_without_verification", return_value=0),
                    mock.patch.object(self.module.observability, "task_pending_dispositions", return_value=self.pending),
                    mock.patch.object(self.module, "claim_usage_reminder", return_value=True,
                                      side_effect=OSError("synthetic disk full") if destination == "receipt" else None),
                    mock.patch.object(self.module.sys, "stderr", stream),
                    mock.patch.object(self.module.observability, "record_task_completed") as completed,
                ):
                    self.assertEqual(self.finish(), 0)
                    completed.assert_called_once_with("synthetic-session", "codex", value="success")


if __name__ == "__main__":
    unittest.main()
