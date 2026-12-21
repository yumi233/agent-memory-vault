from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = REPO_ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import agent_memory_observability as observability
import agent_memory_shadow as shadow


BASELINE_CONFIG = (
    "[observability]\n"
    "enabled = true\n"
    "stale_adoption_enforcement = \"shadow\"\n"
    "metadata_enforcement = \"shadow\"\n\n"
    "[shadow]\nstatus = \"observing\"\n\n"
    "[semantic_retrieval]\nranking_version = \"hybrid-v2-shadow\"\n"
)
GATE_STARTED_AT = "2026-08-01T00:00:00+00:00"


def digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


class ShadowCarryForwardTests(unittest.TestCase):
    """A Runtime upgrade under an active Hybrid v2 cutover."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.config_root = self.root / "runtime"
        (self.config_root / "config").mkdir(parents=True)
        self.backups = self.config_root / "backups"
        self.backups.mkdir(mode=0o700)
        self.shadow_root = self.config_root / "shadow"
        self.config_file = self.config_root / "config" / "agent-memory.toml"
        self.private_write(self.config_file, BASELINE_CONFIG.encode("utf-8"))
        self.baseline = self.config_file.read_bytes()
        self.baseline_sha = hashlib.sha256(self.baseline).hexdigest()
        self.private_write(
            self.config_root / "config" / "runtime-transition.json",
            json.dumps({"preflight_attestation": {"config_sha256": self.baseline_sha}}).encode("utf-8"),
        )
        self.manifest = self.config_root / "config" / "runtime-manifest.json"
        self.write_manifest(installed_at="2026-07-30T00:00:00+00:00", install_id="a" * 64)
        patches = (
            mock.patch.object(shadow, "CONFIG_ROOT", self.config_root),
            mock.patch.object(shadow, "SHADOW_ROOT", self.shadow_root),
            mock.patch.object(shadow, "STATE_DB", self.config_root / "state.sqlite"),
            mock.patch.object(shadow, "MANIFEST_PATH", self.manifest),
            mock.patch.object(shadow, "config_path", return_value=self.config_file),
            mock.patch.object(shadow, "load_config", side_effect=self.load_test_config),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        benchmark_root = self.config_root / "benchmarks"
        benchmark_root.mkdir(mode=0o700)
        self.benchmark_file = benchmark_root / "private-quality.json"
        self.private_write(self.benchmark_file, json.dumps({
            "schema_version": 1,
            "privacy": "private_local",
            "cases": [
                {
                    "id": "auto-closeout",
                    "query": "Codex 每次对话结束怎么自动归档",
                    "expected": ["工作流/Agent记忆收尾决策规则.md"],
                    "required_at": 5,
                },
                *[
                    {
                        "id": f"required-{index}",
                        "query": f"private quality case {index}",
                        "expected": [f"工作流/fixture-{index}.md"],
                        "required_at": 5,
                    }
                    for index in range(2, 6)
                ],
            ],
        }, ensure_ascii=False).encode("utf-8"))
        self.dataset_binding = shadow.private_benchmark_binding(str(self.benchmark_file))

    @staticmethod
    def private_write(path: Path, raw: bytes) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o600)

    def load_test_config(self) -> dict[str, object]:
        return tomllib.loads(self.config_file.read_text(encoding="utf-8"))

    def write_manifest(
        self,
        *,
        installed_at: str,
        install_id: str,
        changed_files: tuple[str, ...] = ("agent_memory_observability.py",),
        revision: str = "v1",
    ) -> None:
        files = {name: digest(name) for name in shadow.CARRYFORWARD_RANKING_CORE_FILES}
        files["agent_memory_observability.py"] = digest("agent_memory_observability.py")
        for name in changed_files:
            files[name] = digest(f"{name}:{revision}")
        self.private_write(self.manifest, json.dumps({
            "installed_at": installed_at,
            "install_id": install_id,
            "files": files,
            "support_files": {"requirements-vector.lock": digest("requirements-vector.lock")},
        }, sort_keys=True).encode("utf-8"))

    def establish_gated_cutover(self) -> dict[str, object]:
        """Seven-day gate passed on the current Runtime and cut over."""

        with mock.patch.object(shadow, "env_value", return_value="7"), mock.patch.object(
            shadow, "utc_now", return_value=GATE_STARTED_AT
        ):
            start = shadow.start_shadow(actor="migration", benchmark_file=str(self.benchmark_file))
        binding = shadow.runtime_binding()
        base_backup = self.backups / "before-cutover.toml"
        self.private_write(base_backup, self.baseline)
        evidence, evidence_sha = shadow._exclusive_json("cutover-gate", {
            "schema_version": 1,
            "kind": "cutover-gate",
            "status": "passed",
            "created_at": "2026-08-08T00:00:01+00:00",
            "shadow_started_at": GATE_STARTED_AT,
            "start_attestation_sha256": start["start_attestation_sha256"],
            "epoch_attestation_sha256": start["start_attestation_sha256"],
            "epoch_number": 0,
            "from_config_sha256": self.baseline_sha,
            "production_config_sha256": self.baseline_sha,
            "manifest_sha256": binding["manifest_sha256"],
            "runtime_installed_at": binding["runtime_installed_at"],
        })
        migrated = shadow.render_cutover_config(
            self.baseline,
            evidence_sha256=evidence_sha,
            evidence_file=str(evidence),
            backup_file=str(base_backup),
            from_config_sha256=self.baseline_sha,
            shadow_started_at=GATE_STARTED_AT,
            runtime_installed_at=binding["runtime_installed_at"],
            manifest_sha256=binding["manifest_sha256"],
            cutover_at="2026-08-08T00:00:02+00:00",
        )
        self.private_write(self.config_file, migrated)
        shadow.reset_config_cache()
        self.assertTrue(shadow.cutover_active())
        return {"evidence_sha256": evidence_sha, "evidence_file": evidence, **start}

    def rollback_cutover(self, name: str = "rolled-back-cutover.toml") -> Path:
        rolled_back = self.backups / name
        result = shadow.rollback(actor="migration", backup_path=str(rolled_back))
        self.assertTrue(result["ok"])
        self.assertEqual(self.config_file.read_bytes(), self.baseline)
        return rolled_back

    def install_upgraded_runtime(
        self,
        *,
        install_id: str = "b" * 64,
        changed_files: tuple[str, ...] = ("agent_memory_observability.py",),
        revision: str = "v2",
        name: str = "runtime-tx-1",
    ) -> Path:
        """Mimic install_runtime: keep the replaced manifest in a private backup."""

        previous = self.backups / name / "config" / "runtime-manifest.json"
        self.private_write(previous, self.manifest.read_bytes())
        installed_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        self.write_manifest(
            installed_at=installed_at,
            install_id=install_id,
            changed_files=changed_files,
            revision=revision,
        )
        return previous

    def benchmark_output(self, **changes: object) -> dict[str, object]:
        output: dict[str, object] = {
            "status": "ok",
            "gate_failures": [],
            "runs": 3,
            "case_count": self.dataset_binding["case_count"],
            "required_case_count": self.dataset_binding["required_case_count"],
            "full_required_case_set": True,
            "required_case_set_sha256": self.dataset_binding["required_case_set_sha256"],
            "mandatory_auto_archive_case_count": self.dataset_binding["mandatory_auto_archive_case_count"],
            "mandatory_auto_archive_passed": True,
            "required": {
                name: {"hit@5": 1.0, "mrr": 0.95}
                for name in ("sqlite", "vector", "hybrid", "canonical_retrieve")
            },
            "latency_ms": {"hybrid": {"cold": 3400.0, "warm_p95": 450.0}},
            "worker_lifecycle": {
                "cold_status": "started", "warm_sample_count": 59,
                "warm_reused_count": 59, "restart_count": 0,
                "failed_or_degraded_count": 0,
            },
        }
        output.update(changes)
        return output

    def attest_benchmark(self, *, dataset_sha256: str | None = None, **changes: object) -> dict[str, object]:
        with mock.patch.dict(os.environ, {"MEMORY_ACTOR": "migration"}):
            return shadow.write_carryforward_benchmark_attestation(
                self.benchmark_output(**changes),
                dataset_sha256=dataset_sha256 or str(self.dataset_binding["dataset_sha256"]),
                production_config_digest=shadow.production_config_sha256(),
            )

    def carry_forward(
        self,
        rolled_back: Path,
        previous: Path,
        *,
        backup_name: str = "before-carryforward.toml",
        canary: tuple[int, int] = (1, 0),
        actor: str = "migration",
    ) -> dict[str, object]:
        with mock.patch.object(observability, "record_source_opened_version"), mock.patch.object(
            observability, "record_declared_event"
        ), mock.patch.object(
            observability, "adopted_stale_without_verification", side_effect=canary
        ):
            return shadow.carryforward(
                actor=actor,
                rolled_back_config=str(rolled_back),
                previous_manifest=str(previous),
                backup_path=str(self.backups / backup_name),
            )

    def upgraded_with_benchmark(self) -> tuple[dict[str, object], Path, Path]:
        gate = self.establish_gated_cutover()
        rolled_back = self.rollback_cutover()
        previous = self.install_upgraded_runtime()
        self.attest_benchmark()
        return gate, rolled_back, previous

    def evidence_files(self, kind: str) -> list[Path]:
        return sorted(self.shadow_root.glob(f"{kind}-*.json"))

    def test_runtime_replacement_orphans_an_active_cutover(self) -> None:
        self.establish_gated_cutover()
        report = shadow.upgrade_transition_report()
        self.assertEqual(report["status"], "rollback_required")
        self.assertEqual(report["reason_code"], "SHADOW_CUTOVER_UPGRADE_REQUIRES_ROLLBACK")
        self.assertEqual(report["mutation"], "none")

        # What a direct overwrite does: a new manifest under the cutover config.
        self.install_upgraded_runtime()
        raw = self.config_file.read_bytes()
        verified = shadow.verify_cutover_config(
            raw,
            self.load_test_config(),
            expected_config_sha256=self.baseline_sha,
        )
        self.assertEqual(verified["reason_code"], "SHADOW_CUTOVER_RUNTIME_MISMATCH")
        self.assertFalse(shadow.cutover_active())
        self.assertEqual(shadow.upgrade_transition_report()["status"], "recovery_required")
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CUTOVER_NOT_ACTIVE"):
            shadow.rollback(actor="migration", backup_path=str(self.backups / "unused.toml"))

    def test_transition_report_allows_baseline_and_fails_closed_when_unreadable(self) -> None:
        report = shadow.upgrade_transition_report()
        self.assertEqual(report["status"], "not_applicable")
        self.assertFalse(report["active_cutover"])
        self.config_file.unlink()
        report = shadow.upgrade_transition_report()
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["reason_code"], "SHADOW_CONFIG_UNREADABLE")

    def test_carryforward_rebinds_rolled_back_cutover_after_ranking_neutral_upgrade(self) -> None:
        gate, rolled_back, previous = self.upgraded_with_benchmark()
        self.assertFalse(shadow.cutover_active())

        result = self.carry_forward(rolled_back, previous)

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "carried_forward")
        self.assertEqual(result["parent_evidence_sha256"], gate["evidence_sha256"])
        self.assertEqual(result["root_cutover_evidence_sha256"], gate["evidence_sha256"])
        shadow.reset_config_cache()
        self.assertTrue(shadow.cutover_active())
        config = self.load_test_config()
        binding = shadow.runtime_binding()
        self.assertEqual(config["semantic_retrieval"]["ranking_version"], "hybrid-v2")
        self.assertEqual(config["observability"]["stale_adoption_enforcement"], "enforce")
        self.assertEqual(config["shadow"]["manifest_sha256"], binding["manifest_sha256"])
        self.assertEqual(config["shadow"]["runtime_installed_at"], binding["runtime_installed_at"])
        self.assertEqual(config["shadow"]["shadow_started_at"], GATE_STARTED_AT)
        self.assertEqual(config["shadow"]["cutover_from_config_sha256"], self.baseline_sha)
        self.assertEqual((self.backups / "before-carryforward.toml").read_bytes(), self.baseline)

        evidence_path = self.evidence_files("cutover-carryforward")[0]
        raw = evidence_path.read_text(encoding="utf-8")
        evidence = json.loads(raw)
        self.assertEqual(evidence["basis"], "runtime-upgrade")
        self.assertEqual(evidence["start_attestation_sha256"], gate["start_attestation_sha256"])
        self.assertEqual(evidence["canary"]["remaining_after_live_verification"], 0)
        self.assertEqual(evidence["install_id_sha256"], binding["install_id_sha256"])
        self.assertEqual(evidence_path.stat().st_mode & 0o777, 0o600)
        for forbidden in ("query", "expected", "excerpt", "正文"):
            self.assertNotIn(forbidden, raw.casefold())

        # The carried-forward cutover stays reversible by the existing command.
        self.rollback_cutover(name="rolled-back-carried.toml")
        self.assertFalse(shadow.cutover_active())

    def test_carryforward_refuses_any_ranking_core_change(self) -> None:
        self.establish_gated_cutover()
        rolled_back = self.rollback_cutover()
        previous = self.install_upgraded_runtime(changed_files=("agent_memory_search.py",))
        self.attest_benchmark()

        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_RANKING_CORE_CHANGED"):
            self.carry_forward(rolled_back, previous)

        self.assertEqual(self.config_file.read_bytes(), self.baseline)
        self.assertEqual(self.evidence_files("cutover-carryforward"), [])
        self.assertFalse((self.backups / "before-carryforward.toml").exists())

    def test_carryforward_requires_the_previous_runtime_rollback(self) -> None:
        _gate, rolled_back, previous = self.upgraded_with_benchmark()
        for path in self.evidence_files("cutover-rollback"):
            path.unlink()

        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_ROLLBACK_MISSING"):
            self.carry_forward(rolled_back, previous)
        self.assertEqual(self.config_file.read_bytes(), self.baseline)

    def test_carryforward_requires_a_fresh_benchmark_with_day_one_pins(self) -> None:
        self.establish_gated_cutover()
        rolled_back = self.rollback_cutover()
        previous = self.install_upgraded_runtime()
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_BENCHMARK_MISSING"):
            self.carry_forward(rolled_back, previous)

        # A passing run on a different private dataset does not count.
        self.attest_benchmark(dataset_sha256="d" * 64)
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_BENCHMARK_MISSING"):
            self.carry_forward(rolled_back, previous)

        # Nor does a run recorded before this Runtime was installed.
        self.attest_benchmark()
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)
        self.write_manifest(
            installed_at=later.replace(microsecond=0).isoformat(),
            install_id="b" * 64,
            revision="v2",
        )
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_BENCHMARK_MISSING"):
            self.carry_forward(rolled_back, previous)
        self.assertEqual(self.config_file.read_bytes(), self.baseline)

    def test_carryforward_benchmark_requires_published_baseline_and_migration_actor(self) -> None:
        with mock.patch.dict(os.environ, {"MEMORY_ACTOR": "claude"}), self.assertRaisesRegex(
            shadow.ShadowGateError, "SHADOW_MUTATION_REQUIRES_MIGRATION_ACTOR"
        ):
            shadow.write_carryforward_benchmark_attestation(
                self.benchmark_output(),
                dataset_sha256=str(self.dataset_binding["dataset_sha256"]),
                production_config_digest=self.baseline_sha,
            )
        self.establish_gated_cutover()
        with self.assertRaisesRegex(shadow.ShadowGateError, "BENCHMARK_PRODUCTION_CONFIG_MISMATCH"):
            self.attest_benchmark()
        self.rollback_cutover()
        with self.assertRaisesRegex(shadow.ShadowGateError, "BENCHMARK_LATENCY_THRESHOLD_FAILED"):
            self.attest_benchmark(latency_ms={"hybrid": {"cold": 9000.0, "warm_p95": 450.0}})
        self.assertEqual(self.evidence_files("carryforward-benchmark"), [])
        self.assertTrue(self.attest_benchmark()["ok"])

    def test_carryforward_rejects_unchanged_runtime_and_unrolled_cutover(self) -> None:
        self.establish_gated_cutover()
        rolled_back_name = self.backups / "never-rolled-back.toml"
        self.private_write(rolled_back_name, self.config_file.read_bytes())
        previous = self.backups / "runtime-tx-0" / "config" / "runtime-manifest.json"
        self.private_write(previous, self.manifest.read_bytes())
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_BASELINE_NOT_PUBLISHED"):
            self.carry_forward(rolled_back_name, previous)

        rolled_back = self.rollback_cutover()
        self.attest_benchmark()
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_RUNTIME_UNCHANGED"):
            self.carry_forward(rolled_back, previous)
        self.assertEqual(self.config_file.read_bytes(), self.baseline)

    def test_carryforward_rejects_substituted_inputs(self) -> None:
        _gate, rolled_back, previous = self.upgraded_with_benchmark()
        other_manifest = self.backups / "other" / "runtime-manifest.json"
        self.private_write(other_manifest, self.manifest.read_bytes())
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_PREVIOUS_MANIFEST_MISMATCH"):
            self.carry_forward(rolled_back, other_manifest)

        tampered = self.backups / "tampered-cutover.toml"
        self.private_write(
            tampered,
            rolled_back.read_bytes().replace(b"enabled = true", b"enabled = false"),
        )
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_ROLLED_BACK_CONFIG_MISMATCH"):
            self.carry_forward(tampered, previous)

        # Editing a field the transform re-renders still changes the bytes the
        # previous Runtime's rollback attestation pinned.
        rewritten = self.backups / "rewritten-cutover.toml"
        self.private_write(
            rewritten,
            rolled_back.read_bytes().replace(b'cutover_at = "', b'cutover_at = "1'),
        )
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_ROLLBACK_MISSING"):
            self.carry_forward(rewritten, previous)

        outside = self.root / "outside.toml"
        outside.write_bytes(rolled_back.read_bytes())
        outside.chmod(0o600)
        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_CARRYFORWARD_ROLLED_BACK_CONFIG_UNSAFE"):
            self.carry_forward(outside, previous)

        with self.assertRaisesRegex(shadow.ShadowGateError, "SHADOW_MUTATION_REQUIRES_MIGRATION_ACTOR"):
            self.carry_forward(rolled_back, previous, actor="claude")
        self.assertEqual(self.config_file.read_bytes(), self.baseline)
        self.assertEqual(self.evidence_files("cutover-carryforward"), [])

    def test_failed_canary_leaves_the_published_baseline(self) -> None:
        _gate, rolled_back, previous = self.upgraded_with_benchmark()
        with self.assertRaisesRegex(shadow.ShadowGateError, "STALE_ADOPTION_CANARY_FAILED"):
            self.carry_forward(rolled_back, previous, canary=(0, 0))
        self.assertEqual(self.config_file.read_bytes(), self.baseline)
        self.assertEqual(self.evidence_files("cutover-carryforward"), [])

    def test_carried_cutover_fails_closed_when_its_chain_is_broken(self) -> None:
        gate, rolled_back, previous = self.upgraded_with_benchmark()
        self.carry_forward(rolled_back, previous)
        shadow.reset_config_cache()
        self.assertTrue(shadow.cutover_active())

        gate_file = Path(str(gate["evidence_file"]))
        payload = json.loads(gate_file.read_text(encoding="utf-8"))
        payload["shadow_started_at"] = "2026-08-02T00:00:00+00:00"
        gate_file.write_text(json.dumps(payload), encoding="utf-8")
        gate_file.chmod(0o600)

        verified = shadow.verify_cutover_config(
            self.config_file.read_bytes(),
            self.load_test_config(),
            expected_config_sha256=self.baseline_sha,
        )
        self.assertEqual(verified["reason_code"], "SHADOW_CUTOVER_CHAIN_INVALID")
        self.assertFalse(shadow.cutover_active())

    def test_second_upgrade_chains_back_to_the_original_gate(self) -> None:
        gate, rolled_back, previous = self.upgraded_with_benchmark()
        first = self.carry_forward(rolled_back, previous)
        shadow.reset_config_cache()

        rolled_back_again = self.rollback_cutover(name="rolled-back-again.toml")
        previous_again = self.install_upgraded_runtime(
            install_id="c" * 64,
            revision="v3",
            name="runtime-tx-2",
        )
        self.attest_benchmark()
        second = self.carry_forward(
            rolled_back_again,
            previous_again,
            backup_name="before-second-carryforward.toml",
        )

        self.assertEqual(second["parent_evidence_sha256"], first["cutover_evidence_sha256"])
        self.assertEqual(second["root_cutover_evidence_sha256"], gate["evidence_sha256"])
        shadow.reset_config_cache()
        self.assertTrue(shadow.cutover_active())
        self.assertEqual(len(self.evidence_files("cutover-carryforward")), 2)


if __name__ == "__main__":
    unittest.main()
