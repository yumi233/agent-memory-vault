from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_audit_autorun as autorun
import agent_memory_host_automation as automation
import agent_memory_doctor as doctor
from agent_memory_state import StateSecurityError, secure_sqlite_connect
import install_audit_launchagent as installer


def args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "reason": "test",
        "min_interval_days": 7,
        "limit": 50,
        "stale_days": 120,
        "open_loop_threshold": 4,
        "timeout": 30,
        "doctor_timeout": 30,
        "skip_doctor": False,
        "notify": True,
        "notify_ok": False,
        "force": False,
        "dry_run": False,
        "json": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class AuditAutorunDoctorTests(unittest.TestCase):
    def test_due_audit_runs_doctor_and_notifies_on_health_warning(self) -> None:
        audit_result = {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps({"findings": []}),
            "stderr": "",
        }
        doctor_result = {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps(
                {"status": "warning", "summary": {"pass": 25, "warn": 1, "fail": 0}}
            ),
            "stderr": "",
        }
        with mock.patch.object(autorun, "run_command", side_effect=[audit_result, doctor_result]), mock.patch.object(
            autorun, "write_report"
        ), mock.patch.object(autorun, "write_doctor_report"), mock.patch.object(
            autorun, "append_run_log"
        ), mock.patch.object(autorun, "notify") as notify_mock:
            payload = autorun.run_audit(args(), None)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["doctor_status"], "warning")
        self.assertEqual(payload["doctor_summary"]["warn"], 1)
        notify_mock.assert_called_once()
        self.assertIn("Doctor=warning", notify_mock.call_args.args[1])

    def test_doctor_error_does_not_erase_successful_audit_timestamp(self) -> None:
        audit_result = {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps({"findings": []}),
            "stderr": "",
        }
        doctor_result = {
            "ok": False,
            "returncode": 2,
            "stdout": json.dumps(
                {"status": "error", "summary": {"pass": 20, "warn": 0, "fail": 1}}
            ),
            "stderr": "",
        }
        with mock.patch.object(autorun, "run_command", side_effect=[audit_result, doctor_result]), mock.patch.object(
            autorun, "write_report"
        ), mock.patch.object(autorun, "write_doctor_report"), mock.patch.object(
            autorun, "append_run_log"
        ), mock.patch.object(autorun, "notify"):
            payload = autorun.run_audit(args(), None)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ran")
        self.assertEqual(payload["doctor_status"], "error")
        self.assertFalse(payload["doctor_ok"])

    def test_skip_doctor_is_explicit(self) -> None:
        audit_result = {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps({"findings": []}),
            "stderr": "",
        }
        with mock.patch.object(autorun, "run_command", return_value=audit_result) as run_mock, mock.patch.object(
            autorun, "write_report"
        ), mock.patch.object(autorun, "append_run_log"), mock.patch.object(autorun, "notify"):
            payload = autorun.run_audit(args(skip_doctor=True, notify=False), None)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(payload["doctor_status"], "skipped")

    def test_install_verification_audit_gives_doctor_a_longer_timeout(self) -> None:
        verification = {"runtime_identity": "a" * 64}
        self.assertEqual(autorun.effective_doctor_timeout(120, None), 120)
        self.assertEqual(autorun.effective_doctor_timeout(120, {}), 120)
        self.assertEqual(
            autorun.effective_doctor_timeout(120, verification),
            autorun.INSTALL_VERIFICATION_DOCTOR_TIMEOUT,
        )
        self.assertEqual(autorun.effective_doctor_timeout(900, verification), 900)
        # Finalize must outwait the content audit plus that Doctor, inside the
        # outer installer's 900s stage limit.
        self.assertGreater(
            installer.DEFAULT_KICKSTART_TIMEOUT,
            180 + autorun.INSTALL_VERIFICATION_DOCTOR_TIMEOUT,
        )
        self.assertLess(installer.DEFAULT_KICKSTART_TIMEOUT, 900)

    def test_run_audit_passes_the_install_floor_to_the_embedded_doctor(self) -> None:
        audit_result = {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps({"findings": []}),
            "stderr": "",
        }
        report = {"status": "ok", "summary": {"pass": 1, "warn": 0, "fail": 0}, "ok": True}
        with mock.patch.object(autorun, "run_command", return_value=audit_result), mock.patch.object(
            autorun, "write_report"
        ), mock.patch.object(autorun, "append_run_log"), mock.patch.object(autorun, "notify"), mock.patch.object(
            autorun, "run_doctor", return_value=report
        ) as doctor_mock:
            autorun.run_audit(
                args(doctor_timeout=120, notify=False), None,
                installation_verification={"runtime_identity": "a" * 64},
            )
            autorun.run_audit(args(doctor_timeout=120, notify=False), None)
        self.assertEqual(
            doctor_mock.call_args_list[0].args[0], autorun.INSTALL_VERIFICATION_DOCTOR_TIMEOUT
        )
        self.assertEqual(doctor_mock.call_args_list[1].args[0], 120)

    def test_closeout_doctor_allows_expected_precommit_memory(self) -> None:
        doctor_result = {
            "ok": True,
            "returncode": 0,
            "stdout": json.dumps({"status": "ok", "summary": {"pass": 26, "warn": 0, "fail": 0}}),
            "stderr": "",
        }
        with mock.patch.object(autorun, "run_command", return_value=doctor_result) as run_mock, mock.patch.object(
            autorun, "write_doctor_report"
        ):
            report = autorun.run_doctor(30, allow_dirty_memory=True)
        self.assertEqual(report["status"], "ok")
        self.assertIn("--allow-dirty-memory", run_mock.call_args.args[0])


@unittest.skipUnless(hasattr(time, "tzset"), "POSIX calendar/timezone regression")
class WeeklyCalendarTests(unittest.TestCase):
    def setUp(self) -> None:
        self.environment = mock.patch.dict(os.environ, {"TZ": "Asia/Shanghai"})
        self.environment.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(self.environment.stop)

    def test_sunday_93_seconds_short_of_seven_days_is_due(self) -> None:
        previous = dt.datetime.fromisoformat("2026-09-20T02:31:37+00:00")
        now = dt.datetime.fromisoformat("2026-09-27T02:30:04+00:00")
        self.assertLess(now - previous, dt.timedelta(days=7))
        self.assertTrue(autorun.audit_due(now, previous, 7))

    def test_monday_recovery_does_not_postpone_next_sunday(self) -> None:
        previous = dt.datetime.fromisoformat("2026-09-28T08:54:19+00:00")
        now = dt.datetime.fromisoformat("2026-10-04T02:30:00+00:00")
        self.assertTrue(autorun.audit_due(now, previous, 7))

    def test_all_triggers_share_the_same_period_boundary(self) -> None:
        previous = dt.datetime.fromisoformat("2026-09-20T02:31:37+00:00")
        before = dt.datetime.fromisoformat("2026-09-27T02:29:59+00:00")
        boundary = before + dt.timedelta(seconds=1)
        self.assertFalse(autorun.audit_due(before, previous, 7))
        self.assertTrue(autorun.audit_due(boundary, previous, 7))
        self.assertFalse(autorun.audit_due(boundary + dt.timedelta(days=1), boundary, 7))

    def test_custom_interval_and_first_run_remain_supported(self) -> None:
        now = dt.datetime.fromisoformat("2026-09-27T02:30:00+00:00")
        self.assertTrue(autorun.audit_due(now, None, 7))
        self.assertFalse(autorun.audit_due(now, now - dt.timedelta(days=2), 3))
        self.assertTrue(autorun.audit_due(now, now - dt.timedelta(days=3), 3))

    def test_calendar_boundary_survives_both_dst_transitions(self) -> None:
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        for previous_text, now_text in (
            ("2026-03-01T10:31:37-05:00", "2026-03-08T10:30:00-04:00"),
            ("2026-10-25T10:31:37-04:00", "2026-11-01T10:30:00-05:00"),
        ):
            with self.subTest(now=now_text):
                previous = dt.datetime.fromisoformat(previous_text)
                now = dt.datetime.fromisoformat(now_text)
                self.assertEqual(automation.audit_week_start(now), now)
                self.assertTrue(autorun.audit_due(now, previous, 7))
                self.assertFalse(autorun.audit_due(now - dt.timedelta(seconds=1), previous, 7))


class AuditPublicationLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        patches = {
            "CONFIG_ROOT": self.root,
            "LATEST_REPORT": self.root / "reports" / "latest-audit.json",
            "LATEST_DOCTOR_REPORT": self.root / "reports" / "latest-doctor.json",
            "RUN_LOG": self.root / "logs" / "audit-runs.jsonl",
            "LOCK_PATH": self.root / "locks" / "audit.lock",
        }
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in patches.items():
            self.stack.enter_context(mock.patch.object(autorun, name, value))
        self.stack.enter_context(mock.patch.object(autorun, "notify"))
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.stack.enter_context(mock.patch.object(autorun, "utc_now_dt", return_value=self.now))
        self.spec = automation.LaunchAgentSpec(
            label="com.example.memory.audit", plist_path=self.root / "Library/LaunchAgents/audit.plist",
            runtime_root=self.root, runtime_python=self.root / "python",
            stdout_path=self.root / "logs/audit-launchd.out.log",
            stderr_path=self.root / "logs/audit-launchd.err.log", working_directory=self.root,
        )
        self.spec.plist_path.parent.mkdir(parents=True)
        self.spec.plist_path.write_bytes(automation.launchagent_bytes(self.spec))

    def launch_output(self, *, running: bool, exit_code: int | None = None, pid: int = 200) -> str:
        arguments = "\n".join(f"\t\t{value}" for value in self.spec.program_arguments)
        return (
            f"\tstate = {'running' if running else 'not running'}\n"
            f"\tprogram = {self.spec.runtime_python}\n\targuments = {{\n{arguments}\n\t}}\n"
            f"\truns = 1\n\tpid = {pid}\n"
            + (f"\tlast exit code = {exit_code}\n" if exit_code is not None else "")
        )

    def scheduler_check(self, *, running: bool, exit_code: int | None = None) -> dict:
        # The real shared Doctor/classifier reads only this disposable fixture.
        with (
            mock.patch.object(doctor.sys, "platform", "darwin"),
            mock.patch.object(doctor, "run", return_value={
                "returncode": 0, "stdout": self.launch_output(running=running, exit_code=exit_code),
            }),
            mock.patch.object(doctor, "AUDIT_REPORT", autorun.LATEST_REPORT),
            mock.patch.object(doctor, "discover_all_audit_launchagents", return_value={"healthy": True}),
        ):
            return doctor.audit_launchagent_doctor_check(
                host_config={"audit_launchagent_label": self.spec.label, "audit_launchagent": str(self.spec.plist_path)},
                runtime_root=self.root, runtime_python=self.spec.runtime_python, home=self.root,
            )

    def command_result(self, payload: dict, returncode: int = 0) -> dict:
        return {"ok": returncode == 0, "returncode": returncode, "stdout": json.dumps(payload), "stderr": ""}

    def embedded_command(self, command: list[str], **_kwargs: object) -> dict:
        if command[1] == str(autorun.AUDIT_SCRIPT):
            return self.command_result({"findings": []})
        report = json.loads(autorun.LATEST_REPORT.read_text())
        self.assertEqual(report["phase"], "content_complete")
        self.assertEqual(report["doctor_status"], "pending")
        self.assertEqual(autorun.read_last_successful_run(), self.now)
        self.assertEqual(autorun.read_last_run()["phase"], "content_complete")
        self.assertFalse(automation.successful_audit_report_freshness(autorun.LATEST_REPORT)["healthy"])
        check = self.scheduler_check(running=True)
        self.assertEqual(check["status"], "fail")  # Standalone verdict is still strict.
        return self.command_result({"status": "error", "summary": {"fail": 1}, "checks": [check]}, 2)

    def run_managed_fixture(self, **overrides: object) -> dict:
        with mock.patch.object(autorun.os, "getppid", return_value=200), mock.patch.object(
            autorun, "run_command", side_effect=self.embedded_command,
        ):
            return autorun.run_audit(args(reason="launchd", notify=False, **overrides), None)

    def test_content_is_published_before_doctor_but_completion_stays_pending(self) -> None:
        result = self.run_managed_fixture()
        self.assertTrue(result["autorun_ok"])
        self.assertTrue(result["external_acceptance_pending"])
        self.assertEqual(result["phase"], "complete")
        persisted = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())
        self.assertEqual(persisted["returncode"], 2)  # Keep the raw child evidence.
        self.assertEqual(persisted["raw_doctor_payload"]["checks"][0]["status"], "fail")
        self.assertEqual(persisted["doctor_payload"]["checks"][0]["status"], "warn")
        self.assertFalse(persisted["doctor_payload"]["checks"][0]["detail"]["healthy"])
        self.assertEqual(self.scheduler_check(running=True, exit_code=0)["status"], "fail")
        self.assertEqual(self.scheduler_check(running=False, exit_code=0)["status"], "pass")
        self.assertEqual(self.scheduler_check(running=False, exit_code=2)["status"], "fail")
        self.assertEqual(self.scheduler_check(running=False)["status"], "fail")
        history = [json.loads(line) for line in autorun.RUN_LOG.read_text().splitlines()]
        self.assertEqual([row["phase"] for row in history], ["content_complete", "complete"])
        self.assertEqual(len({row["run_id"] for row in history}), 1)

    def test_previous_exit_two_is_preserved_while_this_exact_new_job_is_pending(self) -> None:
        original = self.launch_output
        with mock.patch.object(self, "launch_output", side_effect=lambda **kw: original(**{**kw, "exit_code": 2})):
            result = self.run_managed_fixture()
        self.assertTrue(result["autorun_ok"])
        persisted = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())
        self.assertEqual(persisted["raw_doctor_payload"]["checks"][0]["detail"]["launchctl"]["last_exit_code"], 2)

    def test_real_observability_failure_is_not_waived_and_skip_does_not_clear_it(self) -> None:
        original = self.embedded_command

        def with_failure(command: list[str], **kwargs: object) -> dict:
            result = original(command, **kwargs)
            if command[1] == str(autorun.DOCTOR_SCRIPT):
                payload = json.loads(result["stdout"])
                payload["checks"].append({"name": "memory_use_observability", "status": "fail"})
                result["stdout"] = json.dumps(payload)
            return result

        with mock.patch.object(self, "embedded_command", side_effect=with_failure):
            result = self.run_managed_fixture()
        self.assertTrue(result["ok"])  # Content and infrastructure are separate.
        self.assertFalse(result["autorun_ok"])
        self.assertEqual(result["doctor_summary"]["fail"], 1)
        self.assertFalse(automation.successful_audit_report_freshness(autorun.LATEST_REPORT)["healthy"])
        with (
            mock.patch.object(autorun, "parse_args", return_value=args()),
            mock.patch.object(autorun, "assert_runtime_ready"),
            mock.patch.object(autorun, "run_command") as command,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(autorun.main(), 2)
        command.assert_not_called()
        skipped = json.loads(output.getvalue())
        self.assertEqual(skipped["status"], "skipped_recent")
        self.assertEqual(skipped["reason_code"], "AUDIT_PREVIOUS_RUN_FAILED")

    def test_inflight_exception_rejects_any_identity_or_health_mismatch(self) -> None:
        self.run_managed_fixture()
        persisted = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())
        detail = persisted["raw_doctor_payload"]["checks"][0]["detail"]
        run_id = detail["success_report"]["run_id"]
        changes = [
            ("configuration_complete", False), ("run_observed", False),
            ("classification.kind", "legacy"), ("scheduler_inventory.healthy", False),
            ("transaction.healthy", False), ("launchctl.query_ok", False),
            ("launchctl.loaded", False), ("launchctl.program_exact", False),
            ("launchctl.arguments_exact", False), ("launchctl.pid", 201),
            ("launchctl.state", "not running"), ("success_report.fresh", False),
            ("success_report.successful", False), ("success_report.phase", "complete"),
            ("success_report.run_id", "other-run"),
        ]
        for path, value in changes:
            with self.subTest(path=path):
                modified = copy.deepcopy(detail)
                target = modified
                pieces = path.split(".")
                for piece in pieces[:-1]:
                    target = target[piece]
                target[pieces[-1]] = value
                self.assertFalse(automation.audit_self_check_inflight(modified, parent_pid=200, run_id=run_id))

    def test_doctor_crash_leaves_incomplete_evidence_and_does_not_fake_success(self) -> None:
        with mock.patch.object(autorun, "run_command", side_effect=[
            self.command_result({"findings": []}), RuntimeError("interrupted"),
        ]):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                autorun.run_audit(args(reason="launchd", notify=False), None)
        self.assertEqual(autorun.previous_run_failure(autorun.read_last_run()), "AUDIT_PREVIOUS_RUN_INCOMPLETE")
        self.assertFalse(automation.successful_audit_report_freshness(autorun.LATEST_REPORT)["healthy"])

    def test_manual_doctor_cannot_use_embedded_running_job_exception(self) -> None:
        self.run_managed_fixture()
        raw = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["raw_doctor_payload"]
        with mock.patch.object(autorun, "run_command", return_value=self.command_result(raw, 2)):
            result = autorun.run_doctor(30)
        self.assertFalse(result["ok"])
        self.assertFalse(result["external_acceptance_pending"])

    def test_malformed_audit_payload_fails_closed(self) -> None:
        for body in ("[]", "null", "invalid"):
            with self.subTest(body=body), mock.patch.object(autorun, "run_command", return_value={
                "ok": True, "returncode": 0, "stdout": body, "stderr": "",
            }):
                result = autorun.run_audit(args(skip_doctor=True, notify=False), None)
                self.assertFalse(result["autorun_ok"])

    def test_lock_contention_and_dry_run_never_execute_audit(self) -> None:
        with (
            mock.patch.object(autorun, "parse_args", return_value=args(dry_run=True)),
            mock.patch.object(autorun, "assert_runtime_ready"),
            mock.patch.object(autorun, "run_command") as command,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(autorun.main(), 0)
        command.assert_not_called()
        self.assertFalse(autorun.RUN_LOG.exists())
        self.assertFalse(autorun.LATEST_REPORT.exists())
        with (
            autorun.audit_lock(),
            mock.patch.object(autorun, "parse_args", return_value=args()),
            mock.patch.object(autorun, "assert_runtime_ready"),
            mock.patch.object(autorun, "run_command") as command,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(autorun.main(), 0)
        command.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["status"], "skipped_locked")

    def test_normal_inflight_check_does_not_send_false_failure_notification(self) -> None:
        with (
            mock.patch.object(autorun.os, "getppid", return_value=200),
            mock.patch.object(autorun, "run_command", side_effect=self.embedded_command),
            mock.patch.object(autorun, "notify") as notification,
        ):
            result = autorun.run_audit(args(reason="launchd", notify=True), None)
        self.assertTrue(result["only_completion_pending"])
        notification.assert_not_called()

    def test_invalid_doctor_exit_is_failure_even_with_ok_json_status(self) -> None:
        for returncode in (2, 124, 127):
            with self.subTest(returncode=returncode), mock.patch.object(autorun, "run_command", return_value=
                self.command_result({"status": "ok", "summary": {"fail": 0}}, returncode)
            ):
                result = autorun.run_doctor(30)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")

    def test_skipping_doctor_cannot_produce_scheduler_acceptance(self) -> None:
        with mock.patch.object(autorun, "run_command", return_value=self.command_result({"findings": []})):
            autorun.run_audit(args(skip_doctor=True, notify=False), None)
        self.assertEqual(self.scheduler_check(running=False, exit_code=0)["status"], "fail")

    def test_history_ignores_non_objects_and_reuses_completed_phase_on_equal_timestamp(self) -> None:
        self.run_managed_fixture()
        with autorun.RUN_LOG.open("a") as handle:
            handle.write("[]\nnull\ninvalid\n")
        self.assertEqual(autorun.read_last_run()["phase"], "complete")
        self.assertEqual(autorun.read_last_successful_run(), self.now)
        self.assertEqual(autorun.previous_run_failure(autorun.read_last_run()), "")

    def test_legacy_doctor_error_remains_failed_when_recent_audit_is_skipped(self) -> None:
        self.assertEqual(autorun.previous_run_failure({
            "ok": True, "status": "ran", "doctor_status": "error",
        }), "AUDIT_PREVIOUS_RUN_FAILED")
        self.assertEqual(autorun.previous_run_failure({
            "ok": True, "status": "ran", "doctor_status": "warning",
        }), "")

    def test_malformed_self_check_details_are_not_an_exception(self) -> None:
        for detail in (None, [], {}, {"launchctl": None}):
            with self.subTest(detail=detail):
                self.assertFalse(automation.audit_self_check_inflight(detail, parent_pid=200, run_id="run"))


class DeferredInstallationAuditTests(unittest.TestCase):
    """Real deferred journals bridge installer, scheduler Doctor, and autorun."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(Path, "home", return_value=self.root))
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        for name, value in {
            "CONFIG_ROOT": self.root, "SCRIPT_ROOT": self.root / "scripts",
            "PYTHON": str(self.root / "python"),
            "LATEST_REPORT": self.root / "reports/latest-audit.json",
            "LATEST_DOCTOR_REPORT": self.root / "reports/latest-doctor.json",
            "RUN_LOG": self.root / "logs/audit_runs.jsonl",
            "LOCK_PATH": self.root / "locks/audit.lock",
        }.items():
            self.stack.enter_context(mock.patch.object(autorun, name, value))
        self.stack.enter_context(mock.patch.object(autorun, "utc_now_dt", return_value=self.now))
        self.stack.enter_context(mock.patch.object(autorun.os, "getppid", return_value=200))
        self.stack.enter_context(mock.patch.object(autorun, "notify"))
        self.spec = automation.LaunchAgentSpec(
            label="com.example.memory.audit", plist_path=self.root / "Library/LaunchAgents/audit.plist",
            runtime_root=self.root, runtime_python=self.root / "python",
            stdout_path=self.root / "logs/audit-launchd.out.log",
            stderr_path=self.root / "logs/audit-launchd.err.log", working_directory=self.root,
        )
        self.spec.runtime_python.write_text("disposable python fixture\n")
        self.spec.runtime_python.chmod(0o700)
        self.spec.memoryctl.parent.mkdir()
        self.spec.memoryctl.write_text("disposable memoryctl fixture\n")
        self.host = {"audit_launchagent_label": self.spec.label, "audit_launchagent": str(self.spec.plist_path)}
        self.stack.enter_context(mock.patch.object(autorun, "load_config", side_effect=lambda: {"host": self.host}))
        self.runtime_status = {"ready": True, "runtime_integrity_sha256": "c" * 64}
        self.stack.enter_context(mock.patch.object(autorun, "assert_runtime_ready", side_effect=lambda *_a, **_kw: self.runtime_status))
        self.stack.enter_context(mock.patch.object(installer, "assert_runtime_ready", side_effect=lambda *_a, **_kw: self.runtime_status))
        self.stack.enter_context(mock.patch.object(installer, "load_config", side_effect=lambda: {"host": self.host}))
        absent = automation.launchctl_health(print_returncode=113, print_stdout="Could not find service", spec=self.spec)
        with mock.patch.object(installer.sys, "platform", "darwin"), mock.patch.object(
            installer, "current_launchctl_health", return_value=absent,
        ):
            result = installer.apply_install(
                self.spec, backup_dir=self.root / "backup", defer_load=True, kickstart_timeout=1,
            )
        self.journal = Path(result["transaction_journal"])
        self.health = installer.launchagent_transaction_health(self.root)
        self.assertFalse(self.health["healthy"])
        self.assertEqual(self.health["status"], "deferred")
        self.stack.enter_context(mock.patch.object(installer, "current_launchctl_health", side_effect=self.loaded_health))

    def launch_output(self, *, running: bool = True, pid: int = 200, exit_code: int = 2) -> str:
        arguments = "\n".join(f"\t\t{value}" for value in self.spec.program_arguments)
        return (
            f"\tstate = {'running' if running else 'not running'}\n"
            f"\tprogram = {self.spec.runtime_python}\n\targuments = {{\n{arguments}\n\t}}\n"
            f"\truns = 1\n\tpid = {pid}\n\tlast exit code = {exit_code}\n"
        )

    def loaded_health(self, _spec: automation.LaunchAgentSpec) -> dict:
        return automation.launchctl_health(print_returncode=0, print_stdout=self.launch_output(), spec=self.spec)

    def scheduler_check(self, *, running: bool = True, exit_code: int = 2) -> dict:
        with (
            mock.patch.object(doctor.sys, "platform", "darwin"),
            mock.patch.object(doctor, "run", return_value={"returncode": 0, "stdout": self.launch_output(running=running, exit_code=exit_code)}),
            mock.patch.object(doctor, "AUDIT_REPORT", autorun.LATEST_REPORT),
        ):
            return doctor.audit_launchagent_doctor_check(
                host_config=self.host, runtime_root=self.root,
                runtime_python=self.spec.runtime_python, home=self.root,
            )

    @staticmethod
    def command_result(payload: dict, returncode: int = 0) -> dict:
        return {"ok": returncode == 0, "returncode": returncode, "stdout": json.dumps(payload), "stderr": ""}

    def embedded_command(self, command: list[str], **_kwargs: object) -> dict:
        if command[1] == str(autorun.AUDIT_SCRIPT):
            return self.command_result({"findings": []})
        check = self.scheduler_check()
        self.assertEqual(check["status"], "fail")
        self.assertFalse(check["detail"]["transaction"]["healthy"])
        return self.command_result({"status": "error", "summary": {"fail": 1}, "checks": [check]}, 2)

    def run_main(self, *, command=None, **overrides: object) -> tuple[int, dict]:
        with (
            mock.patch.object(autorun, "parse_args", return_value=args(reason="launchd", notify=False, **overrides)),
            mock.patch.object(autorun, "run_command", side_effect=command or self.embedded_command),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            result = autorun.main()
        return result, json.loads(output.getvalue())

    def seed_same_week_failure(self) -> None:
        failed = {
            "time": self.now.isoformat(), "status": "ran", "ok": True,
            "doctor_status": "error", "doctor_ok": False,
        }
        autorun.write_report(failed)
        autorun.append_run_log(failed)
        self.assertFalse(autorun.audit_due(self.now, autorun.read_last_successful_run(), 7))

    def test_real_deferred_transaction_runs_same_week_and_consumes_bound_success_once(self) -> None:
        self.seed_same_week_failure()
        code, result = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ran")
        self.assertTrue(result["autorun_ok"])
        self.assertTrue(result["only_completion_pending"])
        context = result["installation_verification"]
        self.assertEqual(context["fixed_state_sha256"], self.health["fixed_state_sha256"])
        self.assertEqual(context["journal_sha256"], self.health["journal_sha256"])
        self.assertEqual(context["runtime_identity"], self.runtime_status["runtime_integrity_sha256"])
        raw = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["raw_doctor_payload"]
        self.assertEqual(raw["checks"][0]["status"], "fail")
        self.assertEqual(installer.launchagent_transaction_health(self.root)["status"], "deferred")
        self.assertEqual(self.scheduler_check()["status"], "fail")
        with mock.patch.object(autorun, "run_command") as commands:
            code, skipped = self.run_main(command=commands)
        commands.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual(skipped["status"], "skipped_recent")
        self.assertNotIn("--force", self.spec.program_arguments)

    def test_a_new_ready_runtime_identity_cannot_reuse_the_bound_success(self) -> None:
        self.assertEqual(self.run_main()[0], 0)
        self.runtime_status["runtime_integrity_sha256"] = "d" * 64
        code, result = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ran")
        self.assertEqual(result["runtime_identity"], "d" * 64)

    def test_old_same_runtime_success_without_transaction_binding_does_not_consume_request(self) -> None:
        legacy = {
            "time": self.now.isoformat(), "run_id": "a" * 32, "phase": "complete",
            "status": "ran", "ok": True, "autorun_ok": True, "doctor_ok": True,
            "doctor_status": "ok", "runtime_identity": self.runtime_status["runtime_integrity_sha256"],
        }
        autorun.write_report(legacy)
        autorun.append_run_log(legacy)
        context = autorun.installation_verification_context(args(reason="launchd"), self.runtime_status)
        self.assertFalse(autorun.installation_audit_verified(context))
        code, result = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ran")
        self.assertNotEqual(result["run_id"], legacy["run_id"])

    def test_child_journal_changed_after_gate_is_not_waived_by_embedded_doctor(self) -> None:
        def tampered_command(command: list[str], **kwargs: object) -> dict:
            if command[1] == str(autorun.DOCTOR_SCRIPT):
                installer.write_journal(self.journal, {"event": "deferred", "tampered_after_gate": True})
            return self.embedded_command(command, **kwargs)
        code, result = self.run_main(command=tampered_command)
        self.assertEqual(code, 2)
        self.assertFalse(result["autorun_ok"])
        self.assertFalse(result["external_acceptance_pending"])
        report = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())
        self.assertEqual(report["doctor_payload"]["checks"][0]["status"], "fail")

    def test_runtime_changed_during_audit_is_not_waived_by_embedded_doctor(self) -> None:
        def changed_runtime_command(command: list[str], **kwargs: object) -> dict:
            result = self.embedded_command(command, **kwargs)
            if command[1] == str(autorun.DOCTOR_SCRIPT):
                self.runtime_status["runtime_integrity_sha256"] = "d" * 64
            return result
        code, result = self.run_main(command=changed_runtime_command)
        self.assertEqual(code, 2)
        self.assertFalse(result["autorun_ok"])
        self.assertFalse(result["external_acceptance_pending"])

    def test_finalize_requires_actual_bound_audit_then_terminal_fixed_and_child_state(self) -> None:
        self.seed_same_week_failure()
        actual_runs = []
        def kickstart(_spec, _timeout):
            code, audit = self.run_main()
            self.assertEqual(code, 0)
            actual_runs.append(audit)
            return automation.launchctl_health(
                print_returncode=0, print_stdout=self.launch_output(running=False, exit_code=0), spec=self.spec,
            )
        with (
            mock.patch.object(installer.sys, "platform", "darwin"),
            mock.patch.object(installer, "_bootout_if_loaded"),
            mock.patch.object(installer, "_bootstrap"),
            mock.patch.object(installer, "_kickstart_and_wait", side_effect=kickstart),
        ):
            completed = installer.finalize_install(self.spec, self.journal, kickstart_timeout=1)
        self.assertEqual(completed["status"], "applied")
        terminal = installer.launchagent_transaction_health(self.root)
        self.assertTrue(terminal["healthy"])
        self.assertEqual(terminal["status"], "terminal")
        self.assertEqual(terminal["child_status"], "completed")
        _, events = installer.read_journal(self.journal)
        self.assertEqual(events[-1]["audit_run_id"], actual_runs[0]["run_id"])
        self.assertEqual(events[-1]["runtime_identity"], self.runtime_status["runtime_integrity_sha256"])
        self.assertEqual(events[-1]["state_read"], "snapshot")
        self.assertEqual(self.scheduler_check(running=False, exit_code=0)["status"], "pass")

    def test_actual_bootstrap_audit_is_valid_even_when_explicit_kickstart_skips_recent(self) -> None:
        self.seed_same_week_failure()
        bootstrap_run = []
        def bootstrap(_spec):
            code, audit = self.run_main()
            self.assertEqual(code, 0)
            bootstrap_run.append(audit)
        def kickstart(_spec, _timeout):
            code, audit = self.run_main()
            self.assertEqual(code, 0)
            self.assertEqual(audit["status"], "skipped_recent")
            return automation.launchctl_health(
                print_returncode=0, print_stdout=self.launch_output(running=False, exit_code=0), spec=self.spec,
            )
        with (
            mock.patch.object(installer.sys, "platform", "darwin"),
            mock.patch.object(installer, "_bootout_if_loaded"),
            mock.patch.object(installer, "_bootstrap", side_effect=bootstrap),
            mock.patch.object(installer, "_kickstart_and_wait", side_effect=kickstart),
        ):
            self.assertEqual(installer.finalize_install(self.spec, self.journal, kickstart_timeout=1)["status"], "applied")
        _, events = installer.read_journal(self.journal)
        self.assertEqual(events[-1]["audit_run_id"], bootstrap_run[0]["run_id"])

    SNAPSHOT_UNAVAILABLE = {
        "ready": False, "phase": "ready",
        "runtime_integrity": {"ok": True}, "config_integrity": {"ok": True},
        "host_hook_integrity": {"ok": True},
        "state": {"ok": False, "reason_code": "RUNTIME_STATE_UNREADABLE"},
    }

    def test_finalize_verification_reads_live_state_when_only_the_snapshot_is_unavailable(self) -> None:
        calls: list[bool] = []

        def readiness(_command: str, *, side_effect_free_state: bool = False) -> dict:
            calls.append(side_effect_free_state)
            if side_effect_free_state:
                raise installer.RuntimeTransitionError("RUNTIME_TRANSITION_INCOMPLETE")
            return self.runtime_status

        with (
            mock.patch.object(installer, "assert_runtime_ready", side_effect=readiness),
            mock.patch.object(installer, "runtime_transition_status", return_value=self.SNAPSHOT_UNAVAILABLE),
        ):
            runtime, state_read = installer._runtime_ready_after_audit()
        self.assertIs(runtime, self.runtime_status)
        self.assertEqual(state_read, "live")
        self.assertEqual(calls, [True, False])

    def test_finalize_verification_prefers_the_snapshot_read(self) -> None:
        runtime, state_read = installer._runtime_ready_after_audit()
        self.assertIs(runtime, self.runtime_status)
        self.assertEqual(state_read, "snapshot")

    def test_finalize_verification_does_not_read_live_state_for_other_runtime_failures(self) -> None:
        broken = {
            "ready": False, "phase": "ready",
            "runtime_integrity": {"ok": True}, "config_integrity": {"ok": True},
            "host_hook_integrity": {"ok": False, "reason_code": "HOST_HOOK_ATTESTATION_MISMATCH"},
            "state": {"ok": False, "reason_code": "RUNTIME_STATE_NOT_CHECKED"},
        }
        with (
            mock.patch.object(
                installer, "assert_runtime_ready",
                side_effect=installer.RuntimeTransitionError("RUNTIME_TRANSITION_INCOMPLETE"),
            ) as readiness,
            mock.patch.object(installer, "runtime_transition_status", return_value=broken),
        ):
            with self.assertRaises(installer.RuntimeTransitionError):
                installer._runtime_ready_after_audit()
        self.assertEqual(readiness.call_count, 1)

    def test_finalize_verification_fails_closed_when_live_state_is_not_ready_either(self) -> None:
        _, prior = self.run_main()
        with (
            mock.patch.object(
                installer, "assert_runtime_ready",
                side_effect=installer.RuntimeTransitionError("RUNTIME_TRANSITION_INCOMPLETE"),
            ) as readiness,
            mock.patch.object(installer, "runtime_transition_status", return_value=self.SNAPSHOT_UNAVAILABLE),
        ):
            with self.assertRaisesRegex(installer.LaunchAgentError, "AUDIT_VERIFICATION_FAILED") as raised:
                installer._completed_deferred_audit(self.spec, self.health, previous_run_id="")
        self.assertEqual(readiness.call_count, 2)
        self.assertEqual(raised.exception.stage, "verify-audit-runtime")
        self.assertEqual(raised.exception.failed_checks, ("runtime_ready",))
        self.assertTrue(prior["run_id"])

    def test_finalize_verification_accepts_committed_wal_left_by_a_read_only_last_close(self) -> None:
        database = self.root.resolve() / "state.sqlite"
        with contextlib.closing(secure_sqlite_connect(database)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE probe (value INTEGER)")
            writer.commit()
        # A commit that overlaps a read-only reader cannot be checkpointed when
        # the writer closes, and the reader cannot checkpoint when it closes
        # last: the frames stay on disk with no process holding the database.
        with contextlib.closing(secure_sqlite_connect(database, read_only=True)) as reader:
            reader.execute("SELECT count(*) FROM probe").fetchone()
            with contextlib.closing(secure_sqlite_connect(database)) as writer:
                writer.execute("INSERT INTO probe VALUES (1)")
                writer.commit()
        self.assertGreater(Path(f"{database}-wal").stat().st_size, 32)

        def readiness(command: str, *, side_effect_free_state: bool = False) -> dict:
            try:
                with contextlib.closing(secure_sqlite_connect(
                    database, read_only=True, side_effect_free=side_effect_free_state,
                )) as connection:
                    self.assertEqual(connection.execute("SELECT value FROM probe").fetchone(), (1,))
            except StateSecurityError as exc:
                raise installer.RuntimeTransitionError(command) from exc
            return self.runtime_status

        _, audit = self.run_main()
        with (
            mock.patch.object(installer, "assert_runtime_ready", side_effect=readiness),
            mock.patch.object(installer, "runtime_transition_status", return_value=self.SNAPSHOT_UNAVAILABLE),
        ):
            evidence = installer._completed_deferred_audit(self.spec, self.health, previous_run_id="")
        self.assertEqual(evidence["run_id"], audit["run_id"])
        self.assertEqual(evidence["state_read"], "live")
        self.assertGreater(Path(f"{database}-wal").stat().st_size, 32)

    def test_failed_finalize_verification_names_its_failed_checks_in_the_rollback_row(self) -> None:
        self.seed_same_week_failure()
        loaded = automation.launchctl_health(
            print_returncode=0, print_stdout=self.launch_output(running=False, exit_code=0), spec=self.spec,
        )
        with (
            mock.patch.object(installer.sys, "platform", "darwin"),
            mock.patch.object(installer, "_bootout_if_loaded"),
            mock.patch.object(installer, "_bootstrap"),
            mock.patch.object(installer, "_kickstart_and_wait", return_value=loaded),
            mock.patch.object(installer, "rollback_prepared", return_value={"restored": True}),
        ):
            with self.assertRaisesRegex(installer.LaunchAgentError, "AUDIT_VERIFICATION_FAILED") as raised:
                installer.finalize_install(self.spec, self.journal, kickstart_timeout=1)
        self.assertIn("report_healthy", raised.exception.failed_checks)
        self.assertIn("context_present", raised.exception.failed_checks)
        self.assertNotIn("runtime_ready", raised.exception.failed_checks)
        self.assertNotIn("transaction_unchanged", raised.exception.failed_checks)
        _, events = installer.read_journal(self.journal)
        self.assertEqual(events[-1]["event"], "rolled_back")
        self.assertEqual(events[-1]["failed_checks"], list(raised.exception.failed_checks))

    def test_old_bound_success_and_new_skipped_job_cannot_fake_a_new_finalize_audit(self) -> None:
        _, prior = self.run_main()
        code, skipped = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(skipped["status"], "skipped_recent")
        with self.assertRaisesRegex(installer.LaunchAgentError, "AUDIT_VERIFICATION_FAILED") as raised:
            installer._completed_deferred_audit(self.spec, self.health, previous_run_id=prior["run_id"])
        self.assertEqual(raised.exception.failed_checks, ("run_id_new",))

    def test_other_doctor_failure_is_preserved_and_never_consumes_the_request(self) -> None:
        def command_with_failure(command: list[str], **kwargs: object) -> dict:
            result = self.embedded_command(command, **kwargs)
            if command[1] == str(autorun.DOCTOR_SCRIPT):
                payload = json.loads(result["stdout"])
                payload["checks"].append({"name": "memory_use_observability", "status": "fail"})
                result["stdout"] = json.dumps(payload)
            return result
        self.seed_same_week_failure()
        code, result = self.run_main(command=command_with_failure)
        self.assertEqual(code, 2)
        self.assertFalse(result["autorun_ok"])
        self.assertEqual(result["doctor_summary"]["fail"], 1)
        self.assertFalse(autorun.installation_audit_verified(result["installation_verification"]))
        self.assertEqual(self.run_main()[1]["status"], "ran")

    def write_outer_install(
        self,
        *,
        launchagent_journal: Path,
        last_started: str = "audit-launchagent-kickstart",
    ) -> dict[str, str]:
        """An installer journal that has published and is kickstarting this job."""

        module = doctor._load_install_posix_module()
        projection = {
            "config_root": str(self.root),
            "platform": sys.platform,
            "runtime_bundle_sha256": "e" * 64,
        }
        binding = {"transaction_id": "a1" * 16, "input_sha256": module._install_input_sha256(projection)}
        path = module._install_journal_path(self.root)
        for event in (
            {"event": "prepared", "input_projection": projection},
            {
                "event": "stage_completed",
                "stage": "audit-launchagent-deferred",
                "result": {"ok": True, "status": "deferred", "transaction_journal": str(launchagent_journal)},
            },
            {"event": "stage_completed", "stage": "publish-ready", "result": {"ok": True, "status": "verified"}},
            {"event": "stage_started", "stage": last_started},
        ):
            module._append_install_event(path, {**binding, **event})
        return binding

    def installing_command(self, command: list[str], **kwargs: object) -> dict:
        """The embedded Doctor, including its real install_orchestration check."""

        if command[1] == str(autorun.AUDIT_SCRIPT):
            return self.command_result({"findings": []})
        scheduler = self.scheduler_check()
        extra_env = kwargs.get("extra_env") or {}
        with mock.patch.object(doctor, "CONFIG_ROOT", self.root), mock.patch.dict(os.environ, extra_env):
            orchestration = doctor.install_orchestration_doctor_check()
        checks = [scheduler, orchestration]
        summary = {name: sum(check["status"] == name for check in checks) for name in ("pass", "warn", "fail")}
        return self.command_result(
            {"status": "error" if summary["fail"] else "ok", "summary": summary, "checks": checks},
            2 if summary["fail"] else 0,
        )

    def test_kickstarted_install_audit_binds_its_own_open_installer(self) -> None:
        binding = self.write_outer_install(launchagent_journal=self.journal)
        self.seed_same_week_failure()

        # Without the binding the embedded Doctor sees its own installer as an
        # abandoned transaction; the job exits 2 and finalize can only time out.
        with mock.patch.object(autorun, "INSTALL_POSIX_SCRIPT", autorun.SCRIPT_ROOT / "missing.py"):
            code, failed = self.run_main(command=self.installing_command)
        self.assertEqual(code, 2)
        raw = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["doctor_payload"]
        orchestration = next(check for check in raw["checks"] if check["name"] == "install_orchestration")
        self.assertEqual(orchestration["detail"]["reason_code"], "INSTALL_TRANSACTION_OPEN")
        self.assertFalse(failed["autorun_ok"])

        real_script = Path(doctor.__file__).resolve().parent / "install-posix.py"
        with mock.patch.object(autorun, "INSTALL_POSIX_SCRIPT", real_script):
            code, result = self.run_main(command=self.installing_command)
        self.assertEqual(code, 0)
        self.assertTrue(result["autorun_ok"])
        self.assertTrue(result["only_completion_pending"])
        payload = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["doctor_payload"]
        orchestration = next(check for check in payload["checks"] if check["name"] == "install_orchestration")
        self.assertEqual(orchestration["status"], "pass")
        self.assertEqual(orchestration["detail"]["transaction_id"], binding["transaction_id"])
        self.assertTrue(autorun.installation_audit_verified(result["installation_verification"]))
        self.assertNotIn("AGENT_MEMORY_INSTALL_TRANSACTION_ID", os.environ)

    def test_kickstarted_audit_checks_live_state_with_committed_wal(self) -> None:
        self.write_outer_install(launchagent_journal=self.journal)
        self.seed_same_week_failure()
        database = self.root.resolve() / "state.sqlite"

        def check_readiness(command: str, *, side_effect_free_state: bool = False) -> dict:
            try:
                with contextlib.closing(secure_sqlite_connect(
                    database, read_only=True, side_effect_free=side_effect_free_state,
                )) as connection:
                    self.assertEqual(connection.execute("PRAGMA query_only").fetchone(), (1,))
                    self.assertEqual(connection.execute("SELECT value FROM probe").fetchone(), (1,))
            except StateSecurityError as exc:
                raise autorun.RuntimeTransitionError(command) from exc
            return self.runtime_status

        with contextlib.closing(secure_sqlite_connect(database)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE probe (value INTEGER)")
            writer.execute("INSERT INTO probe VALUES (1)")
            writer.commit()
            real_script = Path(doctor.__file__).resolve().parent / "install-posix.py"
            with mock.patch.object(autorun, "INSTALL_POSIX_SCRIPT", real_script), mock.patch.object(
                autorun, "assert_runtime_ready", side_effect=check_readiness,
            ):
                code, result = self.run_main(command=self.installing_command)

        self.assertEqual(code, 0)
        self.assertTrue(result["autorun_ok"])
        self.assertTrue(autorun.installation_audit_verified(result["installation_verification"]))

    def test_install_binding_requires_the_exact_kickstarting_installer(self) -> None:
        real_script = Path(doctor.__file__).resolve().parent / "install-posix.py"
        cases = (
            {"launchagent_journal": self.root / "other" / "audit-launchagent-transaction.jsonl"},
            {"launchagent_journal": self.journal, "last_started": "publish-ready"},
        )
        for overrides in cases:
            with self.subTest(**{key: str(value) for key, value in overrides.items()}):
                journal_path = self.root / "state" / "install-orchestration.jsonl"
                if journal_path.exists():
                    journal_path.unlink()
                self.write_outer_install(**overrides)
                with mock.patch.object(autorun, "INSTALL_POSIX_SCRIPT", real_script):
                    code, result = self.run_main(command=self.installing_command)
                self.assertEqual(code, 2)
                self.assertFalse(result["autorun_ok"])
                payload = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["doctor_payload"]
                orchestration = next(
                    check for check in payload["checks"] if check["name"] == "install_orchestration"
                )
                self.assertEqual(orchestration["detail"]["reason_code"], "INSTALL_TRANSACTION_OPEN")

    def test_standalone_doctor_never_receives_the_install_binding(self) -> None:
        self.write_outer_install(launchagent_journal=self.journal)
        real_script = Path(doctor.__file__).resolve().parent / "install-posix.py"
        captured: list[dict] = []

        def capture(command: list[str], **kwargs: object) -> dict:
            captured.append(dict(kwargs.get("extra_env") or {}))
            return self.installing_command(command, **kwargs)

        with mock.patch.object(autorun, "INSTALL_POSIX_SCRIPT", real_script), mock.patch.object(
            autorun, "run_command", side_effect=capture
        ):
            result = autorun.run_doctor(30)
        self.assertEqual(captured, [{}])
        self.assertFalse(result["ok"])

    def test_standalone_doctor_cannot_use_the_deferred_self_check_exception(self) -> None:
        self.run_main()
        raw = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["raw_doctor_payload"]
        with mock.patch.object(autorun, "run_command", return_value=self.command_result(raw, 2)):
            result = autorun.run_doctor(30)
        self.assertFalse(result["ok"])
        self.assertFalse(result["external_acceptance_pending"])

    def test_context_and_report_tampering_rejects_the_embedded_exception(self) -> None:
        _, result = self.run_main()
        context = result["installation_verification"]
        raw = json.loads(autorun.LATEST_DOCTOR_REPORT.read_text())["raw_doctor_payload"]
        detail = raw["checks"][0]["detail"]
        self.assertTrue(automation.audit_self_check_inflight(
            detail, parent_pid=200, run_id=result["run_id"], installation_verification=context,
        ))
        mutations = [
            (f"transaction.{key}", "tampered") for key in automation.AUDIT_INSTALL_VERIFICATION_BINDINGS
        ] + [
            ("transaction.recovery_required_seen", True), ("transaction.status", "pending"),
            ("transaction.child_status", "completed"), ("label", "other"), ("plist_path", "/other"),
            ("success_report.runtime_identity", "d" * 64),
            ("success_report.installation_verification", {}), ("success_report.run_id", "other"),
            ("success_report.fresh", False), ("launchctl.pid", 201),
            ("launchctl.arguments_exact", False), ("launchctl.state", "not running"),
        ]
        for path, value in mutations:
            with self.subTest(path=path):
                changed = copy.deepcopy(detail)
                target = changed
                pieces = path.split(".")
                for piece in pieces[:-1]:
                    target = target[piece]
                target[pieces[-1]] = value
                self.assertFalse(automation.audit_self_check_inflight(
                    changed, parent_pid=200, run_id=result["run_id"], installation_verification=context,
                ))
        self.assertFalse(automation.audit_self_check_inflight(detail, parent_pid=200, run_id=result["run_id"]))

    def test_request_rejects_actual_recovery_events_and_unterminated_child_tail(self) -> None:
        original = self.journal.read_bytes()
        for suffix in (
            b'{"event":"recovery_required"}\n{"event":"deferred"}\n',
            b'{"event":"recovery_required"}',
        ):
            with self.subTest(suffix=suffix):
                self.journal.write_bytes(original + suffix)
                self.assertIsNone(autorun.installation_verification_context(args(reason="launchd"), self.runtime_status))
        self.journal.write_bytes(original)
        installer.append_launchagent_state(
            self.spec, transaction_id=self.health["transaction_id"], journal_path=self.journal,
            event="recovery_required",
        )
        self.assertIsNone(autorun.installation_verification_context(args(reason="launchd"), self.runtime_status))

    def test_request_rejects_wrong_parent_missing_config_or_unready_runtime(self) -> None:
        with mock.patch.object(autorun.os, "getppid", return_value=201):
            self.assertIsNone(autorun.installation_verification_context(args(reason="launchd"), self.runtime_status))
        for status in ({"ready": False, "runtime_integrity_sha256": "c" * 64}, {"ready": True}):
            self.assertIsNone(autorun.installation_verification_context(args(reason="launchd"), status))
        self.assertIsNone(autorun.installation_verification_context(args(reason="manual"), self.runtime_status))
        self.assertIsNone(autorun.installation_verification_context(args(reason="launchd", skip_doctor=True), self.runtime_status))
        self.host.pop("audit_launchagent_label")
        self.assertIsNone(autorun.installation_verification_context(args(reason="launchd"), self.runtime_status))

    def test_dry_run_only_reports_transaction_bound_request_without_mutation(self) -> None:
        self.seed_same_week_failure()
        before = (autorun.RUN_LOG.read_bytes(), autorun.LATEST_REPORT.read_bytes(), self.journal.read_bytes())
        with mock.patch.object(autorun, "run_command") as commands:
            code, result = self.run_main(command=commands, dry_run=True)
        commands.assert_not_called()
        self.assertEqual(code, 0)
        self.assertTrue(result["installation_verification_due"])
        self.assertTrue(result["would_run"])
        self.assertEqual(before, (autorun.RUN_LOG.read_bytes(), autorun.LATEST_REPORT.read_bytes(), self.journal.read_bytes()))


if __name__ == "__main__":
    unittest.main()
