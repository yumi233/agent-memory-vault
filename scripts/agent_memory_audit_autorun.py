#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from agent_memory_env import RuntimeTransitionError, assert_runtime_ready, env_value, expand_path, load_config
from agent_memory_lock import try_lock, unlock
from agent_memory_host_automation import (
    AUDIT_LAUNCHAGENT_LABEL_PATTERN,
    LaunchAgentSpec,
    audit_self_check_inflight,
    audit_week_start,
)
from install_audit_launchagent import deferred_audit_verification_context
from agent_memory_state import (
    ensure_private_directory,
    harden_private_file,
    secure_append_text,
)


SCRIPT_ROOT = Path(__file__).resolve().parent
CONFIG_ROOT = expand_path(env_value("CONFIG_ROOT", "$HOME/.config/agent-memory")).resolve()
AUDIT_SCRIPT = SCRIPT_ROOT / "agent_memory_audit.py"
DOCTOR_SCRIPT = SCRIPT_ROOT / "agent_memory_doctor.py"
INSTALL_POSIX_SCRIPT = SCRIPT_ROOT / "install-posix.py"
PYTHON = env_value("PYTHON", sys.executable)
RUN_LOG = expand_path(env_value("AUDIT_RUN_LOG", str(CONFIG_ROOT / "logs" / "audit_runs.jsonl"))).resolve()
LATEST_REPORT = expand_path(env_value("AUDIT_REPORT", str(CONFIG_ROOT / "reports" / "latest-audit.json"))).resolve()
LATEST_DOCTOR_REPORT = CONFIG_ROOT / "reports" / "latest-doctor.json"
LOCK_PATH = CONFIG_ROOT / "locks" / "audit.lock"

# The installer waits on the audit it kickstarts.  On a busy machine the
# embedded Doctor can outlast the weekly default; a timeout there fails the
# audit, rolls the LaunchAgent back and leaves the install transaction
# interrupted (seen 2026-11-29 at load ~20).  An install-verification audit
# therefore gets at least this long.  install_audit_launchagent's
# DEFAULT_KICKSTART_TIMEOUT has to cover it.
INSTALL_VERIFICATION_DOCTOR_TIMEOUT = 420
DEFAULT_DOCTOR_TIMEOUT = 300


def effective_doctor_timeout(
    requested: int, installation_verification: dict[str, Any] | None
) -> int:
    """Doctor timeout for this run; install-verification audits get a floor."""

    if installation_verification:
        return max(requested, INSTALL_VERIFICATION_DOCTOR_TIMEOUT)
    return requested


def utc_now_dt() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def utc_now() -> str:
    return utc_now_dt().isoformat()


@contextlib.contextmanager
def audit_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a+", encoding="utf-8") as handle:
        try:
            acquired = try_lock(handle)
        except OSError:
            acquired = False
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            unlock(handle)


def parse_time(value: str) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def read_last_run(*, successful_only: bool = False) -> dict[str, Any]:
    if not RUN_LOG.exists():
        return {}
    latest: dt.datetime | None = None
    result: dict[str, Any] = {}
    try:
        lines = RUN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict) or item.get("status") not in {"ran", "error"}:
            continue
        if successful_only and (item.get("status") != "ran" or not item.get("ok")):
            continue
        parsed = parse_time(str(item.get("time", "")))
        if parsed and (latest is None or parsed >= latest):
            latest = parsed
            result = item
    return result


def read_last_successful_run() -> dt.datetime | None:
    return parse_time(str(read_last_run(successful_only=True).get("time", "")))


def audit_due(now: dt.datetime, last_run: dt.datetime | None, interval_days: int) -> bool:
    if last_run is None:
        return True
    if interval_days == 7:
        return last_run < audit_week_start(now)
    return (now - last_run) >= dt.timedelta(days=interval_days)


def previous_run_failure(previous: dict[str, Any]) -> str:
    if previous.get("phase", "complete") != "complete":
        return "AUDIT_PREVIOUS_RUN_INCOMPLETE"
    if (
        previous.get("ok") is False
        or previous.get("autorun_ok") is False
        or previous.get("doctor_ok") is False
        or previous.get("doctor_status") == "error"
    ):
        return "AUDIT_PREVIOUS_RUN_FAILED"
    return ""


def installation_verification_context(
    args: argparse.Namespace, runtime_status: dict[str, Any],
) -> dict[str, Any] | None:
    """Use only a validated deferred transaction as an installation request."""

    if (
        args.reason != "launchd" or args.skip_doctor
        or not isinstance(runtime_status, dict) or runtime_status.get("ready") is not True
        or not re.fullmatch(r"[0-9a-f]{64}", str(runtime_status.get("runtime_integrity_sha256", "")))
        or SCRIPT_ROOT.parent.resolve() != CONFIG_ROOT.resolve()
    ):
        return None
    host = load_config().get("host", {})
    if not isinstance(host, dict):
        return None
    label = host.get("audit_launchagent_label")
    plist = host.get("audit_launchagent")
    if (
        not isinstance(label, str) or not AUDIT_LAUNCHAGENT_LABEL_PATTERN.fullmatch(label)
        or not isinstance(plist, str) or not plist.strip()
    ):
        return None
    spec = LaunchAgentSpec(
        label=label, plist_path=Path(os.path.abspath(str(expand_path(plist)))),
        runtime_root=CONFIG_ROOT, runtime_python=Path(os.path.abspath(PYTHON)),
        stdout_path=CONFIG_ROOT / "logs" / "audit-launchd.out.log",
        stderr_path=CONFIG_ROOT / "logs" / "audit-launchd.err.log",
        working_directory=Path.home(),
    )
    context = deferred_audit_verification_context(spec, parent_pid=os.getppid())
    if context is None:
        return None
    return {**context, "runtime_identity": runtime_status["runtime_integrity_sha256"]}


def installation_audit_verified(context: dict[str, Any]) -> bool:
    """Consume the deferred request only with this Runtime's completed audit."""

    if RUN_LOG.is_symlink() or not RUN_LOG.is_file():
        return False
    try:
        lines = RUN_LOG.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(item, dict) and item.get("phase") == "complete"
            and item.get("status") == "ran" and item.get("ok") is True
            and item.get("autorun_ok") is True and item.get("doctor_ok") is True
            and item.get("doctor_status") in {"ok", "warning"}
            and item.get("runtime_identity") == context["runtime_identity"]
            and item.get("installation_verification") == context
        ):
            return True
    return False


def run_command(
    command: list[str],
    timeout: int = 180,
    *,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    started_at = utc_now()
    env = {
        key: value
        for key, value in os.environ.items()
        if not any(token in key.upper() for token in ("KEY", "TOKEN", "SECRET", "PASSWORD", "COOKIE", "CREDENTIAL"))
        and "PROXY" not in key.upper()
    }
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    if extra_env:
        env.update(extra_env)
    try:
        completed = subprocess.run(
            command,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        return {
            "command": command,
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "started_at": started_at,
            "finished_at": utc_now(),
            "ok": completed.returncode == 0,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "command": command,
            "returncode": 124,
            "stdout": exc.stdout or "",
            "stderr": f"timeout after {timeout}s",
            "started_at": started_at,
            "finished_at": utc_now(),
            "ok": False,
        }
    except OSError as exc:
        return {
            "command": command,
            "returncode": 127,
            "stdout": "",
            "stderr": str(exc),
            "started_at": started_at,
            "finished_at": utc_now(),
            "ok": False,
        }


def append_run_log(payload: dict[str, Any]) -> None:
    summary = {
        "time": payload.get("time"),
        "reason": payload.get("reason"),
        "status": payload.get("status"),
        "phase": payload.get("phase"),
        "run_id": payload.get("run_id"),
        "runtime_identity": payload.get("runtime_identity", ""),
        "installation_verification": payload.get("installation_verification"),
        "ok": payload.get("ok"),
        "autorun_ok": payload.get("autorun_ok"),
        "findings_count": payload.get("findings_count", 0),
        "doctor_status": payload.get("doctor_status", "skipped"),
        "doctor_ok": payload.get("doctor_ok"),
        "doctor_summary": payload.get("doctor_summary", {}),
        "doctor_report_path": payload.get("doctor_report_path", ""),
        "report_path": payload.get("report_path", ""),
        "detail": payload.get("detail", ""),
    }
    secure_append_text(RUN_LOG, json.dumps(summary, ensure_ascii=False, sort_keys=True) + "\n")


def write_report(payload: dict[str, Any]) -> None:
    ensure_private_directory(LATEST_REPORT.parent)
    temporary = LATEST_REPORT.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    harden_private_file(temporary)
    os.replace(temporary, LATEST_REPORT)
    harden_private_file(LATEST_REPORT)


def write_doctor_report(payload: dict[str, Any]) -> None:
    ensure_private_directory(LATEST_DOCTOR_REPORT.parent)
    temporary = LATEST_DOCTOR_REPORT.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    harden_private_file(temporary)
    os.replace(temporary, LATEST_DOCTOR_REPORT)
    harden_private_file(LATEST_DOCTOR_REPORT)


def notify(title: str, message: str) -> None:
    if sys.platform != "darwin":
        return
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_message = message.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(
        [
            "osascript",
            "-e",
            f'display notification "{safe_message}" with title "{safe_title}" sound name "default"',
        ],
        timeout=5,
        check=False,
    )


def outer_install_binding_env(installation_verification: dict[str, Any]) -> dict[str, str]:
    """Bind the embedded Doctor to the installer kickstarting this exact job.

    launchd does not pass the installer's environment to the audit it starts,
    so the Doctor would report its own, still-finalizing installer as an open
    transaction. Only the validated deferred request of a ready Runtime, whose
    open outer install is at ``audit-launchagent-kickstart`` and created this
    request's LaunchAgent journal, receives the binding. The Doctor still
    verifies it against the live journal; nothing here makes a check pass.
    """

    # A live audit can overlap committed WAL frames. Use the normal query-only
    # readiness check so the installer binding is checked against live state.
    try:
        runtime = assert_runtime_ready("audit-autorun")
    except RuntimeTransitionError:
        return {}
    if (
        runtime.get("ready") is not True
        or runtime.get("runtime_integrity_sha256") != installation_verification.get("runtime_identity")
    ):
        return {}
    try:
        spec = importlib.util.spec_from_file_location(
            "_agent_memory_install_posix_autorun",
            INSTALL_POSIX_SCRIPT,
        )
        if spec is None or spec.loader is None:
            return {}
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        binding = module.install_kickstart_binding(
            CONFIG_ROOT,
            launchagent_journal=str(installation_verification.get("journal_path", "")),
        )
    except Exception:  # pragma: no cover - defensive import/read boundary
        return {}
    if not isinstance(binding, dict):
        return {}
    return {
        "AGENT_MEMORY_INSTALL_TRANSACTION_ID": str(binding.get("transaction_id", "")),
        "AGENT_MEMORY_INSTALL_INPUT_SHA256": str(binding.get("input_sha256", "")),
    }


def run_doctor(
    timeout: int, allow_dirty_memory: bool = False, *,
    launchd_parent_pid: int | None = None, run_id: str = "",
    installation_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    command = [PYTHON, str(DOCTOR_SCRIPT), "--json"]
    if allow_dirty_memory:
        command.append("--allow-dirty-memory")
    binding_env = (
        outer_install_binding_env(installation_verification)
        if installation_verification is not None and launchd_parent_pid is not None
        else {}
    )
    result = run_command(command, timeout=timeout, extra_env=binding_env)
    doctor_payload: dict[str, Any] = {}
    parse_error = ""
    try:
        parsed = json.loads(str(result.get("stdout", "")))
    except json.JSONDecodeError:
        parse_error = "doctor returned non-json output"
    else:
        if isinstance(parsed, dict):
            doctor_payload = parsed
        else:
            parse_error = "doctor returned a non-object payload"
    raw_payload = copy.deepcopy(doctor_payload)
    completion_pending = False
    checks = doctor_payload.get("checks")
    if installation_verification is not None:
        try:
            runtime = assert_runtime_ready("audit-autorun")
        except RuntimeTransitionError:
            installation_verification = None
        else:
            if (
                runtime.get("ready") is not True
                or runtime.get("runtime_integrity_sha256") != installation_verification.get("runtime_identity")
            ):
                installation_verification = None
    if (
        launchd_parent_pid is not None and result.get("returncode") in {0, 2}
        and isinstance(checks, list) and checks
        and all(isinstance(check, dict) and check.get("status") in {"pass", "warn", "fail"} for check in checks)
        and sum(check.get("name") == "audit_launchagent" for check in checks) == 1
    ):
        for check in checks:
            if check.get("name") != "audit_launchagent":
                continue
            if audit_self_check_inflight(
                check.get("detail", {}), parent_pid=launchd_parent_pid, run_id=run_id,
                installation_verification=installation_verification,
            ):
                completion_pending = True
                check["status"] = "warn"
                check["message"] = "This exact audit job is still running; external exit-code acceptance is pending."
                check["detail"]["completion_pending"] = True
        if completion_pending:
            doctor_payload["summary"] = {
                name: sum(check["status"] == name for check in checks)
                for name in ("pass", "warn", "fail")
            }
            doctor_payload["status"] = "error" if doctor_payload["summary"]["fail"] else "warning"
            doctor_payload["ok"] = doctor_payload["status"] != "error"
    status = str(doctor_payload.get("status", "error")) if doctor_payload else "error"
    summary = doctor_payload.get("summary") if isinstance(doctor_payload.get("summary"), dict) else {}
    ok = bool((result.get("ok") or completion_pending) and status in {"ok", "warning"} and not parse_error)
    if not ok:
        status = "error"
    report = {
        "time": utc_now(),
        "status": status,
        "summary": summary,
        "ok": ok,
        "returncode": result.get("returncode"),
        "assessment_scope": "embedded_audit",
        "external_acceptance_pending": completion_pending,
        "only_completion_pending": bool(completion_pending and summary.get("fail") == 0 and summary.get("warn") == 1),
        "stderr": str(result.get("stderr", "")).strip()[:1000],
        "detail": parse_error,
        "doctor_payload": doctor_payload,
    }
    if completion_pending:
        report["raw_doctor_payload"] = raw_payload
    write_doctor_report(report)
    return report


def run_audit(
    args: argparse.Namespace, last_run: dt.datetime | None, *,
    installation_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    command = [
        PYTHON,
        str(AUDIT_SCRIPT),
        "--json",
        "--limit",
        str(args.limit),
        "--stale-days",
        str(args.stale_days),
        "--open-loop-threshold",
        str(args.open_loop_threshold),
    ]
    result = run_command(command, timeout=args.timeout)
    payload: dict[str, Any] = {
        "time": utc_now(),
        "run_id": uuid.uuid4().hex,
        "runtime_identity": installation_verification.get("runtime_identity", "") if installation_verification else "",
        "installation_verification": installation_verification,
        "phase": "content_complete",
        "reason": args.reason,
        "status": "ran" if result["ok"] else "error",
        "ok": bool(result["ok"]),
        "last_successful_audit": last_run.isoformat() if last_run else "",
        "min_interval_days": args.min_interval_days,
        "report_path": str(LATEST_REPORT),
        "command": command,
        "returncode": result["returncode"],
        "stderr": str(result.get("stderr", "")).strip()[:1000],
        "findings_count": 0,
        "audit_payload": {},
        "doctor_status": "skipped" if args.skip_doctor else "pending",
        "doctor_summary": {},
        "doctor_report_path": str(LATEST_DOCTOR_REPORT),
    }
    if result["ok"]:
        try:
            audit_payload = json.loads(str(result["stdout"]))
        except json.JSONDecodeError:
            payload["status"] = "error"
            payload["ok"] = False
            payload["detail"] = "audit returned non-json output"
        else:
            if not isinstance(audit_payload, dict):
                audit_payload = {}
                payload["status"] = "error"
                payload["ok"] = False
                payload["detail"] = "audit returned a non-object payload"
            findings = audit_payload.get("findings", [])
            if not isinstance(findings, list):
                findings = []
            payload["findings_count"] = len(findings)
            payload["audit_db"] = audit_payload.get("audit_db", "")
            payload["audit_payload"] = audit_payload
    else:
        payload["detail"] = "audit command failed"

    # Publish content evidence first. It remains explicitly incomplete for
    # scheduler acceptance until the embedded Doctor has actually returned.
    write_report(payload)
    append_run_log(payload)
    if not args.skip_doctor:
        doctor_report = run_doctor(
            effective_doctor_timeout(args.doctor_timeout, installation_verification),
            allow_dirty_memory=args.reason == "closeout",
            launchd_parent_pid=os.getppid() if args.reason == "launchd" else None,
            run_id=payload["run_id"],
            installation_verification=installation_verification,
        )
        payload["doctor_status"] = doctor_report["status"]
        payload["doctor_summary"] = doctor_report["summary"]
        payload["doctor_ok"] = doctor_report["ok"]
        payload["external_acceptance_pending"] = doctor_report.get("external_acceptance_pending", False)
        payload["only_completion_pending"] = doctor_report.get("only_completion_pending", False)
        if doctor_report.get("detail"):
            payload["doctor_detail"] = doctor_report["detail"]

    payload["phase"] = "complete"
    payload["autorun_ok"] = bool(payload["ok"] and payload.get("doctor_ok", True))
    write_report(payload)
    append_run_log(payload)

    doctor_status = str(payload.get("doctor_status", "skipped"))
    doctor_alert = doctor_status == "error" or (doctor_status == "warning" and not payload.get("only_completion_pending"))
    if args.notify and payload["ok"] and (payload["findings_count"] or doctor_alert):
        parts = []
        if payload["findings_count"]:
            parts.append(f"内容 audit 有 {payload['findings_count']} 个待看项")
        if doctor_alert:
            summary = payload.get("doctor_summary", {})
            parts.append(
                f"基础设施 Doctor={doctor_status}"
                f"（warn={summary.get('warn', 0)}, fail={summary.get('fail', 0)}）"
            )
        notify("Agent 记忆体检", "；".join(parts) + "。请查看 latest-audit.json / latest-doctor.json。")
    elif args.notify_ok and payload["autorun_ok"]:
        notify("Agent 记忆体检", "本次 audit 与 Doctor 均已完成，未发现新的待看项。")
    elif args.notify and not payload["ok"]:
        notify("Agent 记忆体检失败", "audit 自动运行失败，请查看 audit-launchd.err.log。")
    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Auto-run Agent Memory audit with interval gating and optional notification.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    parser.add_argument("--reason", default="manual", help="Trigger source: closeout, launchd, hook, or manual.")
    parser.add_argument("--force", action="store_true", help="Run even when the last audit is still recent.")
    parser.add_argument("--dry-run", action="store_true", help="Only report whether audit would run; do not write report/log.")
    parser.add_argument("--notify", action="store_true", help="Show a macOS notification when findings exist or audit fails.")
    parser.add_argument("--notify-ok", action="store_true", help="Also notify when audit succeeds with zero findings.")
    parser.add_argument("--skip-doctor", action="store_true", help="Skip the read-only infrastructure Doctor for this run.")
    parser.add_argument("--min-interval-days", type=int, default=7, help="Default 7 uses local Sunday 10:30 calendar periods; other values use elapsed days.")
    parser.add_argument("--limit", type=int, default=50, help="Maximum visible findings to store in the report.")
    parser.add_argument("--stale-days", type=int, default=120, help="Forwarded stale threshold for agent_memory_audit.py.")
    parser.add_argument("--open-loop-threshold", type=int, default=4, help="Forwarded open-loop threshold for agent_memory_audit.py.")
    parser.add_argument("--timeout", type=int, default=180, help="Seconds before audit command times out.")
    parser.add_argument("--doctor-timeout", type=int, default=DEFAULT_DOCTOR_TIMEOUT, help="Seconds before the read-only Doctor times out.")
    args = parser.parse_args()
    args.min_interval_days = max(args.min_interval_days, 1)
    args.limit = max(args.limit, 1)
    args.stale_days = max(args.stale_days, 1)
    args.open_loop_threshold = max(args.open_loop_threshold, 1)
    args.doctor_timeout = max(args.doctor_timeout, 1)
    return args


def main() -> int:
    args = parse_args()
    try:
        runtime_status = assert_runtime_ready("audit-autorun")
    except RuntimeTransitionError:
        payload = {
            "ok": False,
            "status": "blocked",
            "reason_code": "RUNTIME_TRANSITION_INCOMPLETE",
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("audit_autorun=blocked reason=RUNTIME_TRANSITION_INCOMPLETE")
        return 2
    with audit_lock() as acquired:
        if not acquired:
            payload = {
                "time": utc_now(), "reason": args.reason, "status": "skipped_locked",
                "ok": True, "findings_count": 0, "report_path": str(LATEST_REPORT), "run_log": str(RUN_LOG),
            }
        else:
            last_run = read_last_successful_run()
            now = utc_now_dt()
            due = audit_due(now, last_run, args.min_interval_days)
            verification = installation_verification_context(args, runtime_status)
            installation_due = bool(verification and not installation_audit_verified(verification))
            if args.dry_run:
                payload = {
                    "time": utc_now(), "reason": args.reason,
                    "status": "dry_run_due" if due or args.force or installation_due else "dry_run_recent",
                    "ok": True, "would_run": bool(due or args.force or installation_due),
                    "doctor_would_run": bool((due or args.force or installation_due) and not args.skip_doctor),
                    "installation_verification_due": installation_due,
                    "last_successful_audit": last_run.isoformat() if last_run else "",
                    "min_interval_days": args.min_interval_days,
                    "report_path": str(LATEST_REPORT), "run_log": str(RUN_LOG),
                }
            elif args.force or due or installation_due:
                payload = run_audit(args, last_run, installation_verification=verification)
            else:
                previous = read_last_run()
                previous_failure = previous_run_failure(previous)
                payload = {
                    "time": utc_now(), "reason": args.reason, "status": "skipped_recent",
                    "ok": not previous_failure, "findings_count": 0,
                    "reason_code": previous_failure,
                    "doctor_status": previous.get("doctor_status", "skipped"),
                    "doctor_ok": previous.get("doctor_ok"),
                    "last_successful_audit": last_run.isoformat() if last_run else "",
                    "min_interval_days": args.min_interval_days,
                    "report_path": str(LATEST_REPORT), "run_log": str(RUN_LOG),
                }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"status={payload['status']} ok={payload['ok']}")
        print(f"last_successful_audit={payload.get('last_successful_audit', '')}")
        print(f"findings_count={payload.get('findings_count', 0)}")
        print(f"report_path={payload.get('report_path', '')}")
    doctor_failed = payload.get("doctor_status") == "error" or payload.get("doctor_ok") is False
    return 0 if payload.get("ok") and not doctor_failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
