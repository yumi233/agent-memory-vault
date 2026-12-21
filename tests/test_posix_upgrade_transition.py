from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_migrate as migrate
import agent_memory_shadow as shadow


ROLLBACK_REQUIRED = {
    "schema_version": 1,
    "mutation": "none",
    "status": "rollback_required",
    "active_cutover": True,
    "cutover_verified_for_installed_runtime": True,
    "reason_code": "SHADOW_CUTOVER_UPGRADE_REQUIRES_ROLLBACK",
}


def load_installer():
    path = SCRIPTS / "install-posix.py"
    loader = importlib.machinery.SourceFileLoader("test_posix_upgrade_transition_installer", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class PosixUpgradeTransitionTests(unittest.TestCase):
    """A managed upgrade must not publish a new Runtime under a live cutover."""

    @staticmethod
    def paths() -> dict[str, Path]:
        return {
            "config_root": Path("/private/runtime"),
            "config": Path("/private/runtime/config/agent-memory.toml"),
            "state": Path("/private/runtime/state.sqlite"),
            "audit": Path("/private/runtime/audit_decisions.sqlite"),
            "config_backup": Path("/private/config-before.toml"),
            "state_backup": Path("/private/state-before.sqlite"),
            "audit_backup": Path("/private/audit-before.sqlite"),
            "hook_backup_dir": Path(),
            "launchagent_backup_dir": Path("/private/launchagent-backups/upgrade-1"),
            "disposition": Path(),
        }

    @staticmethod
    def discovered() -> dict[str, object]:
        return {
            "mode": "upgrade",
            "config_exists": True,
            "state_exists": True,
            "configured": {
                "memory_root": Path("/private/vault"),
                "git_root": Path("/private/vault"),
                "state_db": Path("/private/runtime/state.sqlite"),
                "audit_db": Path("/private/runtime/audit_decisions.sqlite"),
            },
            "environment": {"AGENT_MEMORY_CONFIG_ROOT": "/private/runtime"},
            "vault": {"ok": True, "mutation": "none"},
        }

    def test_probe_fails_closed_without_the_source_transition_report(self) -> None:
        module = load_installer()
        for config_plan in (
            {"ok": True},
            {"ok": True, "runtime_upgrade_transition": "not_applicable"},
            {"ok": True, "runtime_upgrade_transition": {"status": "not_applicable"}},
        ):
            with self.subTest(config_plan=config_plan):
                transition = module.runtime_upgrade_transition(config_plan)
                self.assertEqual(transition["status"], "unavailable")
                self.assertEqual(transition["reason_code"], "RUNTIME_UPGRADE_TRANSITION_UNAVAILABLE")

    def test_plan_reports_rollback_required_and_stays_read_only(self) -> None:
        module = load_installer()
        args = mock.Mock(host=[], no_host_hooks=True)
        with (
            mock.patch.object(module, "private_paths", return_value=self.paths()),
            mock.patch.object(module, "host_policy", return_value=([], ["--no-host-hooks"])),
            mock.patch.object(module, "select_supported_python", return_value=Path("/opt/python3.13")),
            mock.patch.object(module, "discover_installation", return_value=self.discovered()),
            mock.patch.object(module, "run_json", return_value={"ok": True, "status": "planned"}),
            mock.patch.object(
                module,
                "source_generated_index_plan",
                return_value={"ok": True, "status": "ready", "blocking": False},
            ),
            mock.patch.object(
                module,
                "source_config_plan",
                return_value={"ok": True, "changed": False, "runtime_upgrade_transition": ROLLBACK_REQUIRED},
            ),
            mock.patch.object(module, "source_state_plan", return_value={"ok": True, "plan": {"blockers": []}}),
            mock.patch.object(
                module,
                "source_audit_plan",
                return_value={"ok": True, "stage": "audit-plan", "status": "ready", "exists": True},
            ),
        ):
            result = module.plan(args)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blocked_reason_code"], "SHADOW_CUTOVER_UPGRADE_REQUIRES_ROLLBACK")
        self.assertEqual(result["runtime_upgrade_transition"], ROLLBACK_REQUIRED)

    def test_apply_refuses_before_any_backup_or_runtime_write(self) -> None:
        module = load_installer()
        args = mock.Mock(
            host=[], no_host_hooks=True,
            config_backup="/private/config-before.toml",
            state_backup="/private/state-before.sqlite",
            audit_backup="/private/audit-before.sqlite",
            disposition_file="", hook_backup_dir="",
            launchagent_backup_dir="/private/launchagent-backups/upgrade-1",
            memory_root="/private/vault", git_root="/private/vault",
            state_db="/private/runtime/state.sqlite",
        )
        for transition in (
            ROLLBACK_REQUIRED,
            {**ROLLBACK_REQUIRED, "status": "recovery_required", "reason_code": "SHADOW_CUTOVER_UNVERIFIABLE"},
        ):
            with (
                self.subTest(status=transition["status"]),
                mock.patch.object(module, "private_paths", return_value=self.paths()),
                mock.patch.object(module, "select_supported_python", return_value=Path("/opt/python3.13")),
                mock.patch.object(module, "discover_installation", return_value=self.discovered()),
                mock.patch.object(
                    module,
                    "source_config_plan",
                    return_value={"ok": True, "changed": False, "runtime_upgrade_transition": transition},
                ),
                mock.patch.object(module, "source_state_plan") as state_plan,
                mock.patch.object(module, "prepare_private_backup_parents") as backups,
                mock.patch.object(module, "run_json") as run,
                mock.patch.object(module, "run_plain") as plain,
            ):
                with self.assertRaises(module.PosixInstallError) as raised:
                    module.apply(args)
                self.assertEqual(raised.exception.reason_code, transition["reason_code"])
                self.assertEqual(raised.exception.stage, "runtime-upgrade-transition")
                self.assertEqual(
                    raised.exception.evidence["runtime_upgrade_transition"]["status"],
                    transition["status"],
                )
                state_plan.assert_not_called()
                backups.assert_not_called()
                run.assert_not_called()
                plain.assert_not_called()

    def test_kickstart_binding_names_only_the_installer_finalizing_that_audit(self) -> None:
        module = load_installer()
        launchagent_journal = "/private/backups/launchagent/audit-launchagent-transaction.jsonl"
        projection = {"config_root": "/private/runtime", "platform": sys.platform, "runtime_bundle_sha256": "e" * 64}
        binding = {"transaction_id": "b2" * 16, "input_sha256": module._install_input_sha256(projection)}

        def journal(*events: dict[str, object]) -> Path:
            root = Path(tempfile.mkdtemp(prefix="kickstart-binding-"))
            self.addCleanup(shutil.rmtree, root, True)
            path = module._install_journal_path(root)
            for event in ({"event": "prepared", "input_projection": projection}, *events):
                module._append_install_event(path, {**binding, **event})
            return root

        deferred = {
            "event": "stage_completed",
            "stage": "audit-launchagent-deferred",
            "result": {"ok": True, "status": "deferred", "transaction_journal": launchagent_journal},
        }
        published = {"event": "stage_completed", "stage": "publish-ready", "result": {"ok": True}}
        kickstart = {"event": "stage_started", "stage": "audit-launchagent-kickstart"}

        root = journal(deferred, published, kickstart)
        self.assertEqual(
            module.install_kickstart_binding(root, launchagent_journal=launchagent_journal),
            binding,
        )
        self.assertIsNone(module.install_kickstart_binding(root, launchagent_journal=""))
        self.assertIsNone(module.install_kickstart_binding(root, launchagent_journal="/private/other.jsonl"))
        for events in (
            (deferred, kickstart),
            (published, kickstart),
            ({**deferred, "result": {**deferred["result"], "ok": False}}, published, kickstart),
            (deferred, published),
            (deferred, published, kickstart, {"event": "interrupted", "stage": "audit-launchagent-kickstart"}),
            (deferred, published, kickstart, {"event": "completed"}),
        ):
            with self.subTest(events=[event.get("stage", event["event"]) for event in events]):
                self.assertIsNone(
                    module.install_kickstart_binding(journal(*events), launchagent_journal=launchagent_journal)
                )
        empty = Path(tempfile.mkdtemp(prefix="kickstart-binding-empty-"))
        self.addCleanup(shutil.rmtree, empty, True)
        self.assertIsNone(module.install_kickstart_binding(empty, launchagent_journal=launchagent_journal))

    def test_source_config_plan_cli_carries_the_read_only_transition_report(self) -> None:
        stream = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["agent_memory_migrate.py", "config-plan", "--json"]),
            mock.patch.object(
                migrate,
                "config_migration_plan",
                return_value={"ok": True, "status": "ready", "changed": False, "_migrated_text": "x"},
            ),
            mock.patch.object(shadow, "upgrade_transition_report", return_value=ROLLBACK_REQUIRED),
            contextlib.redirect_stdout(stream),
        ):
            self.assertEqual(migrate.main(), 0)
        payload = json.loads(stream.getvalue())
        self.assertEqual(payload["runtime_upgrade_transition"], ROLLBACK_REQUIRED)
        self.assertNotIn("_migrated_text", payload)


if __name__ == "__main__":
    unittest.main()
