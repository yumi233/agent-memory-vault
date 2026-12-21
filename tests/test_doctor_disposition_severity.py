from __future__ import annotations

import contextlib
import copy
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_doctor as doctor
import agent_memory_observability as observability


class DoctorDispositionSeverityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memory_search_log(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              query TEXT NOT NULL,
              result_count INTEGER NOT NULL,
              used_paths TEXT,
              query_sha256 TEXT,
              query_length INTEGER,
              sources TEXT,
              duration_ms INTEGER,
              created_at TEXT NOT NULL
            );
            """
        )
        observability.ensure_schema(self.conn)
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('disposition_tracking_enabled_at',?)",
            ("2000-01-01T00:00:00+00:00",),
        )
        self.task_id = observability.task_ref("disposition-severity-fixture", "codex")
        self.memory_id = "a" * 64
        self.content_sha256 = "b" * 64
        self.event("task_seen", "seen")

    def event(self, event_type: str, value: str, **kwargs: object) -> None:
        observability._insert_event(
            self.conn,
            actor="codex",
            task_id=self.task_id,
            event_type=event_type,
            source="agent_declared" if event_type == "adoption_declared" else "tool_observed",
            value=value,
            **kwargs,
        )

    def candidate(self, *, opened: bool = False, requires_verification: bool = False) -> None:
        if opened:
            self.event(
                "source_opened", "yes",
                memory_versions=[{
                    "memory_id": self.memory_id,
                    "content_sha256": self.content_sha256,
                    "policy_state": "expired" if requires_verification else "current",
                    "requires_live_verification": requires_verification,
                }],
            )
        else:
            self.event("search_completed", "success", memory_ids=[self.memory_id])

    def check(self) -> dict[str, object]:
        self.conn.commit()
        before = self.conn.total_changes
        result = doctor.memory_use_observability_doctor_check(self.conn)
        self.assertEqual(self.conn.total_changes, before, "Doctor must not label or repair the ledger")
        self.assertEqual(result["name"], "memory_use_observability")
        return result

    def test_only_returned_gap_is_warning_and_preserves_success_and_unknown(self) -> None:
        self.candidate()
        self.event("adoption_declared", "unknown", memory_ids=[self.memory_id])
        self.event("task_completed", "success")

        result = self.check()

        self.assertEqual(result["status"], "warn")
        self.assertFalse(result["detail"]["usage_evidence_complete"])
        self.assertTrue(result["detail"]["business_task_completion_is_separate"])
        self.assertEqual(result["detail"]["chain_gaps"]["returned_without_disposition"], 1)
        self.assertEqual(result["detail"]["advisory_disposition_gaps"]["tasks_with_missing_disposition"], 1)
        self.assertFalse(any(result["detail"]["blocking_chain_gaps"].values()))
        self.assertEqual(
            [tuple(row) for row in self.conn.execute(
                "SELECT event_type,value FROM memory_use_events "
                "WHERE event_type IN ('adoption_declared','task_completed') ORDER BY id"
            )],
            [("adoption_declared", "unknown"), ("task_completed", "success")],
        )

    def test_only_opened_gap_is_warning_not_adoption(self) -> None:
        self.candidate(opened=True)
        self.event("task_completed", "success")

        result = self.check()

        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["detail"]["chain_gaps"]["opened_without_disposition"], 1)
        self.assertEqual(result["detail"]["chain_gaps"]["adopted_without_source_opened"], 0)
        self.assertFalse(result["detail"]["usage_evidence_complete"])

    def test_explicit_current_disposition_is_complete(self) -> None:
        self.candidate()
        self.event("adoption_declared", "reference_only", memory_ids=[self.memory_id])
        self.event("task_completed", "success")

        result = self.check()

        self.assertEqual(result["status"], "pass")
        self.assertTrue(result["detail"]["usage_evidence_complete"])
        self.assertFalse(any(result["detail"]["chain_gaps"].values()))

    def test_each_disposition_gap_is_advisory_not_success(self) -> None:
        baseline = observability.build_report(self.conn, days=7)
        for key in ("returned_without_disposition", "opened_without_disposition", "tasks_with_missing_disposition"):
            with self.subTest(key=key):
                report = copy.deepcopy(baseline)
                report["cross_metrics"]["chain_health"][key] = 1
                with mock.patch.object(observability, "build_report", return_value=report):
                    result = self.check()
                self.assertEqual(result["status"], "warn")
                self.assertFalse(result["detail"]["usage_evidence_complete"])
                self.assertEqual(result["detail"]["advisory_disposition_gaps"][key], 1)
                self.assertNotIn(key, result["detail"]["blocking_chain_gaps"])

    def test_unsafe_adoption_remains_failure(self) -> None:
        self.candidate()
        self.event(
            "adoption_declared", "adopted",
            memory_versions=[{
                "memory_id": self.memory_id,
                "content_sha256": self.content_sha256,
                "policy_state": "current",
                "requires_live_verification": False,
            }],
        )
        self.event("task_completed", "success")

        result = self.check()

        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["detail"]["blocking_chain_gaps"]["adopted_without_source_opened"], 1)

    def test_stale_adoption_without_verification_remains_failure(self) -> None:
        self.candidate(opened=True, requires_verification=True)
        self.event(
            "adoption_declared", "adopted",
            memory_versions=[{
                "memory_id": self.memory_id,
                "content_sha256": self.content_sha256,
                "policy_state": "expired",
                "requires_live_verification": True,
            }],
        )
        self.event("task_completed", "success")

        result = self.check()

        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["detail"]["blocking_chain_gaps"]["adopted_stale_without_live_verification"], 1)

    def test_each_other_chain_gap_still_overrides_advisory_warning(self) -> None:
        self.candidate()
        self.event("task_completed", "success")
        baseline = observability.build_report(self.conn, days=7)
        fault_paths = {
            "orphan_event_tasks": ("cross_metrics", "chain_health", "orphan_event_tasks"),
            "tasks_without_hook_denominator": ("tool_observed", "tasks_without_hook_denominator"),
            "shadow_missing_denominator": ("cross_metrics", "shadow_7d", "missing_denominator"),
            "shadow_privacy_violation": ("cross_metrics", "shadow_7d", "privacy_violation"),
        }
        for key, path in fault_paths.items():
            with self.subTest(key=key):
                report = copy.deepcopy(baseline)
                target = report
                for segment in path[:-1]:
                    target = target[segment]
                target[path[-1]] = 1
                with mock.patch.object(observability, "build_report", return_value=report):
                    result = self.check()
                self.assertEqual(result["status"], "fail")
                self.assertEqual(result["detail"]["blocking_chain_gaps"][key], 1)
                self.assertEqual(result["detail"]["advisory_disposition_gaps"]["returned_without_disposition"], 1)

    def test_labels_without_task_seen_remain_failure(self) -> None:
        report = observability.build_report(self.conn, days=7)
        report["cross_metrics"]["applicable_yes"]["labels_without_task_seen"] = {
            "human_declared": {"total": 1},
        }
        with mock.patch.object(observability, "build_report", return_value=report):
            result = self.check()
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["detail"]["blocking_chain_gaps"]["labels_without_task_seen"], 1)

    def test_invalid_hygiene_cannot_be_downgraded_by_missing_disposition(self) -> None:
        self.candidate()
        self.event("task_completed", "success")
        with mock.patch.object(doctor, "observability_event_hygiene", return_value={"invalid_task_refs": 1}):
            result = self.check()
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["detail"]["invalid_task_refs"], 1)
        self.assertFalse(result["detail"]["usage_evidence_complete"])

    def test_missing_schema_remains_failure(self) -> None:
        with contextlib.closing(sqlite3.connect(":memory:")) as empty:
            result = doctor.memory_use_observability_doctor_check(empty)
        self.assertEqual(result["status"], "fail")
        self.assertGreater(result["detail"]["missing_privacy_columns"], 0)
        self.assertEqual(result["detail"]["blocking_chain_gaps"], {"report_unavailable": 1})

    def test_unavailable_report_remains_failure(self) -> None:
        for error in (sqlite3.OperationalError("fixture"), ValueError("fixture"), TypeError("fixture")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(observability, "build_report", side_effect=error):
                    result = self.check()
                self.assertEqual(result["status"], "fail")
                self.assertEqual(result["detail"]["blocking_chain_gaps"], {"report_unavailable": 1})

    def test_malformed_report_cannot_be_read_as_empty_success(self) -> None:
        for report in ({}, None, {"tool_observed": [], "cross_metrics": None}):
            with self.subTest(report=report):
                with mock.patch.object(observability, "build_report", return_value=report):
                    result = self.check()
                self.assertEqual(result["status"], "fail")
                self.assertFalse(result["detail"]["usage_evidence_complete"])


if __name__ == "__main__":
    unittest.main()
