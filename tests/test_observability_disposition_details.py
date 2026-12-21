from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_observability as observability


START = "2026-09-20T16:07:25+00:00"


def isolated_ledger() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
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
    observability.ensure_schema(conn)
    conn.execute(
        "INSERT INTO meta(key,value) VALUES('observability_enabled_at',?)", (START,)
    )
    conn.execute(
        "UPDATE meta SET value=? WHERE key='disposition_tracking_enabled_at'", (START,)
    )
    return conn


class DispositionDetailsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = isolated_ledger()
        self.addCleanup(self.conn.close)
        self.sequence = 0

    def event(self, *, actor: str = "codex", task: str = "a" * 64,
              event_type: str, source: str = "tool_observed", value: str,
              memory_ids: tuple[str, ...] = (), versions: tuple[dict[str, object], ...] = (),
              labeler_ref: str = "", timestamp: str = "") -> str:
        self.sequence += 1
        created_at = timestamp or (
            dt.datetime.fromisoformat(START) + dt.timedelta(seconds=self.sequence)
        ).isoformat()
        with mock.patch.object(observability, "utc_now", return_value=created_at):
            return observability._insert_event(
                self.conn, actor=actor, task_id=task, event_type=event_type,
                source=source, value=value, memory_ids=memory_ids,
                memory_versions=versions, labeler_ref=labeler_ref,
            )

    @staticmethod
    def version(memory_id: str, content_hash: str, *, stale: bool = False) -> dict[str, object]:
        return {
            "memory_id": memory_id,
            "content_sha256": content_hash,
            "policy_state": "expired" if stale else "current",
            "requires_live_verification": stale,
        }

    def details(self, **kwargs: object) -> dict[str, object]:
        return observability.build_disposition_details(self.conn, since=START, **kwargs)

    def test_default_report_unchanged_and_details_use_identical_gap_sets(self) -> None:
        returned, opened, both, resolved = (str(index) * 64 for index in range(1, 5))
        self.event(event_type="task_seen", value="seen")
        self.event(event_type="search_completed", value="success", memory_ids=(returned, both, resolved))
        for memory_id, content_hash in ((opened, "5" * 64), (both, "6" * 64)):
            self.event(event_type="source_opened", value="yes", versions=(self.version(memory_id, content_hash),))
        self.event(event_type="adoption_declared", source="agent_declared", value="rejected", memory_ids=(resolved,))
        self.event(event_type="task_completed", value="success")
        # In-flight and synthetic observations are not disposition obligations.
        self.event(task="b" * 64, event_type="search_completed", value="success", memory_ids=("7" * 64,))
        self.event(actor="test", task="c" * 64, event_type="search_completed", value="success", memory_ids=("8" * 64,))
        self.event(actor="test", task="c" * 64, event_type="task_completed", value="success")
        plain = observability.build_report(self.conn, since=START)
        expanded = observability.build_report(self.conn, since=START, include_disposition_details=True)
        details = expanded.pop("disposition_details")
        self.assertEqual(expanded, plain)
        self.assertNotIn("disposition_details", plain)
        self.assertEqual(details["counts"], {
            "returned_without_disposition": 2,
            "opened_without_disposition": 2,
            "tasks_with_missing_disposition": 1,
            "adopted_stale_without_live_verification": 0,
        })
        for name, value in details["counts"].items():
            self.assertEqual(plain["cross_metrics"]["chain_health"][name], value)
        page = details["missing_disposition"]
        self.assertEqual((page["total"], page["offset"], page["returned"], page["has_more"]), (3, 0, 3, False))
        by_memory = {row["memory_id"]: row for row in page["rows"]}
        self.assertEqual(by_memory[returned]["disposition_gap"], "returned")
        self.assertEqual(by_memory[returned]["opened_content_sha256s"], [])
        self.assertEqual(by_memory[opened]["disposition_gap"], "opened")
        self.assertEqual(by_memory[opened]["opened_content_sha256s"], ["5" * 64])
        self.assertEqual(by_memory[both]["disposition_gap"], "returned_and_opened")
        self.assertEqual(by_memory[both]["candidate_event_count"], 2)
        self.assertTrue(by_memory[both]["last_returned_at"])
        self.assertTrue(by_memory[both]["last_opened_at"])
        self.assertTrue(by_memory[both]["last_successful_completion_at"])

    def test_offset_and_fractional_enabled_markers_preserve_default_cutoff(self) -> None:
        for marker in (
            "2026-09-20T18:00:00+08:00",
            "2026-09-20T18:00:00.125+08:00",
        ):
            with self.subTest(marker=marker), contextlib.closing(isolated_ledger()) as conn:
                conn.execute(
                    "UPDATE meta SET value=? WHERE key='observability_enabled_at'", (marker,)
                )
                conn.execute(
                    "UPDATE meta SET value='2026-09-20T00:00:00+00:00' "
                    "WHERE key='disposition_tracking_enabled_at'"
                )
                with mock.patch.object(observability, "utc_now", return_value="2026-09-20T12:00:00+00:00"):
                    observability._insert_event(
                        conn, actor="codex", task_id="a" * 64,
                        event_type="search_completed", source="tool_observed", value="success",
                        memory_ids=("b" * 64,),
                    )
                    observability._insert_event(
                        conn, actor="codex", task_id="a" * 64,
                        event_type="task_completed", source="tool_observed", value="success",
                    )
                plain = observability.build_report(conn, since="2026-09-20T11:00:00+00:00")
                expanded = observability.build_report(
                    conn, since="2026-09-20T11:00:00+00:00", include_disposition_details=True,
                )
                details = expanded.pop("disposition_details")
                self.assertEqual(expanded, plain)
                self.assertEqual(plain["effective_since"], marker)
                self.assertEqual(details["effective_since"], marker)
                self.assertEqual(details["counts"]["returned_without_disposition"], 0)
                self.assertEqual(details["missing_disposition"]["total"], 0)

    def test_pagination_is_bounded_stable_and_never_claims_full_delivery(self) -> None:
        self.event(event_type="search_completed", value="success", memory_ids=tuple(str(index) * 64 for index in range(1, 5)))
        self.event(event_type="task_completed", value="success")
        first = self.details(details_limit=2)["missing_disposition"]
        second = self.details(details_limit=2, details_offset=2)["missing_disposition"]
        beyond = self.details(details_limit=2, details_offset=10)["missing_disposition"]
        self.assertEqual((first["total"], first["returned"], first["has_more"]), (4, 2, True))
        self.assertEqual((second["total"], second["offset"], second["returned"], second["has_more"]), (4, 2, 2, False))
        self.assertEqual((beyond["total"], beyond["offset"], beyond["returned"], beyond["has_more"]), (4, 10, 0, False))
        self.assertEqual([row["memory_id"] for row in first["rows"] + second["rows"]], [str(index) * 64 for index in range(1, 5)])
        for options, reason in (
            ({"details_limit": 0}, "observability_details_limit_invalid"),
            ({"details_limit": 501}, "observability_details_limit_invalid"),
            ({"details_limit": True}, "observability_details_limit_invalid"),
            ({"details_offset": -1}, "observability_details_offset_invalid"),
            ({"details_offset": False}, "observability_details_offset_invalid"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, reason):
                self.details(**options)

    def test_completion_tracking_cutoff_and_later_cycles_match_aggregates(self) -> None:
        memory_id = "b" * 64
        before = (dt.datetime.fromisoformat(START) - dt.timedelta(seconds=1)).isoformat()
        self.event(event_type="search_completed", value="success", memory_ids=("c" * 64,), timestamp=before)
        self.event(event_type="task_completed", value="success", timestamp=before)
        self.event(event_type="search_completed", value="success", memory_ids=(memory_id,))
        self.event(event_type="adoption_declared", source="agent_declared", value="reference_only", memory_ids=(memory_id,))
        self.event(event_type="task_completed", value="success")
        self.assertEqual(self.details()["missing_disposition"]["total"], 0)
        self.event(event_type="search_completed", value="success", memory_ids=(memory_id,))
        self.event(event_type="task_completed", source="agent_declared", value="success")
        self.event(event_type="task_completed", value="failure")
        self.assertEqual(self.details()["missing_disposition"]["total"], 0)
        self.event(event_type="task_completed", value="success")
        self.assertEqual(self.details()["missing_disposition"]["total"], 1)
        self.event(event_type="adoption_declared", source="human_declared", value="rejected", memory_ids=(memory_id,))
        self.assertEqual(self.details()["missing_disposition"]["total"], 0)
        self.conn.execute("DELETE FROM meta WHERE key='disposition_tracking_enabled_at'")
        self.assertEqual(self.details()["missing_disposition"]["total"], 0)

    def test_three_stale_version_rows_and_authoritative_exact_verification(self) -> None:
        memory_id = "b" * 64
        for content_hash in ("1" * 64, "2" * 64, "3" * 64, "4" * 64):
            version = self.version(memory_id, content_hash, stale=True)
            self.event(event_type="source_opened", value="yes", versions=(version,))
            self.event(event_type="adoption_declared", source="agent_declared", value="adopted", versions=(version,))
        # Version 1 has no verification. Version 2 ends no, after yes.
        for value in ("yes", "no"):
            self.event(event_type="live_verified", source="human_declared", value=value,
                       versions=(self.version(memory_id, "2" * 64, stale=True),),
                       labeler_ref="https://private.example/SECRET-VERIFY-REF")
        self.event(event_type="live_verified", source="independent_model", value="unknown",
                   versions=(self.version(memory_id, "3" * 64, stale=True),), labeler_ref="SECRET-MODEL-SESSION")
        self.event(event_type="live_verified", source="agent_declared", value="yes",
                   versions=(self.version(memory_id, "4" * 64, stale=True),))
        self.event(event_type="task_completed", value="success")
        details = self.details()
        page = details["stale_adopted_without_live_verification"]
        self.assertEqual((page["total"], page["returned"], page["has_more"]), (3, 3, False))
        rows = {row["last_adopted_content_sha256"]: row for row in page["rows"]}
        self.assertEqual(rows["1" * 64]["last_verification_content_sha256"], "")
        self.assertEqual(rows["1" * 64]["verification_evidence_refs"], [])
        last = rows["2" * 64]
        self.assertEqual(last["last_verification_value"], "no")
        self.assertEqual(last["last_verification_source"], "human_declared")
        self.assertEqual(last["last_verification_content_sha256"], "2" * 64)
        self.assertEqual(last["verification_event_count"], 2)
        self.assertEqual({ref["type"] for ref in last["verification_evidence_refs"]}, {"ledger_event_sha256", "labeler_ref_sha256"})
        self.assertEqual(len(last["opened_content_sha256s"]), 4)
        encoded = json.dumps(details)
        self.assertNotIn("SECRET", encoded)
        self.assertNotIn("https://", encoded)
        paged = self.details(details_limit=1, details_offset=1)["stale_adopted_without_live_verification"]
        self.assertEqual((paged["total"], paged["returned"], paged["has_more"]), (3, 1, True))

    def test_privacy_and_read_only_source_helper_without_runtime_bypass(self) -> None:
        secrets = ["SECRET-BODY", "SECRET-QUERY", "SECRET-RAW-TASK", "https://private.example/session", "/private/source/path"]
        task_hash = observability.task_ref(secrets[2], "codex")
        memory_id = observability.memory_ref(secrets[4])
        version = self.version(memory_id, "f" * 64, stale=True)
        version["body"] = secrets[0]
        version["session_url"] = secrets[3]
        self.event(task=task_hash, event_type="source_opened", value="yes", versions=(version,))
        self.event(task=task_hash, event_type="task_completed", value="success")
        self.conn.execute(
            "INSERT INTO memory_search_log(query,result_count,used_paths,sources,search_status,created_at) VALUES(?,0,?,'sqlite','success',?)",
            (secrets[1], secrets[4], START),
        )
        # Legacy arbitrary columns remain data and are never selected/projected.
        self.conn.execute("ALTER TABLE memory_use_events ADD COLUMN source_body TEXT")
        self.conn.execute("ALTER TABLE memory_use_events ADD COLUMN raw_task_context TEXT")
        self.conn.execute("ALTER TABLE memory_use_events ADD COLUMN source_url TEXT")
        self.conn.execute("UPDATE memory_use_events SET source_body=?,raw_task_context=?,source_url=?", (secrets[0], secrets[2], secrets[3]))
        self.conn.commit()
        changes = self.conn.total_changes
        schema = self.conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        self.conn.execute("PRAGMA query_only=ON")
        with (
            mock.patch.object(observability, "assert_runtime_ready", side_effect=AssertionError("must not run Runtime")),
            mock.patch.object(observability, "connect", side_effect=AssertionError("must not access configured database")),
            mock.patch.object(observability, "ensure_schema", side_effect=AssertionError("must not migrate")),
        ):
            details = self.details()
        self.assertEqual(self.conn.total_changes, changes)
        self.assertEqual(self.conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall(), schema)
        self.assertTrue(details["ok"])
        self.assertEqual(details["mutation"], "none")
        self.assertFalse(details["contains_private_content"])
        encoded = json.dumps(details)
        for secret in secrets:
            self.assertNotIn(secret, encoded)
        row = details["missing_disposition"]["rows"][0]
        self.assertEqual((row["task_hash"], row["memory_id"]), (task_hash, memory_id))

    def test_corrupt_values_fail_closed_without_echoing_private_input(self) -> None:
        for column, value in (
            ("actor", "SECRET-ACTOR"),
            ("task_id", "https://private.example/SECRET-TASK"),
            ("event_type", "SECRET-EVENT"),
            ("source", "SECRET-SOURCE"),
            ("value", "SECRET-VALUE"),
            ("created_at", "9999-SECRET-TIMESTAMP"),
            ("memory_ids_json", '["SECRET-MEMORY"]'),
            ("memory_ids_json", '[42]'),
            ("memory_versions_json", '[{"memory_id":"SECRET-MEMORY","content_sha256":"SECRET-HASH"}]'),
            ("task_class", "SECRET-TASK-CLASS"),
            ("labeler_ref_sha256", "SECRET-EVIDENCE-REF"),
        ):
            with self.subTest(column=column), contextlib.closing(isolated_ledger()) as conn:
                with mock.patch.object(observability, "utc_now", return_value=START):
                    observability._insert_event(conn, actor="codex", task_id="a" * 64,
                                                event_type="search_completed", source="tool_observed",
                                                value="success", memory_ids=("b" * 64,))
                conn.execute(f"UPDATE memory_use_events SET {column}=?", (value,))
                with self.assertRaises(ValueError) as error:
                    observability.build_disposition_details(conn, since=START)
                self.assertEqual(str(error.exception), "observability_details_ledger_invalid")
                self.assertNotIn("SECRET", str(error.exception))

    def test_source_helper_defaults_to_seven_days_and_cli_keeps_runtime_gate(self) -> None:
        with mock.patch.object(observability, "build_report", return_value={"disposition_details": {"ok": True}}) as report:
            self.assertEqual(observability.build_disposition_details(self.conn), {"ok": True})
        self.assertEqual(report.call_args.kwargs["days"], 7)
        with mock.patch.object(sys, "argv", ["observe", "report", "--include-disposition-details", "--details-limit", "2", "--details-offset", "3"]):
            args = observability.parse_args()
        self.assertTrue(args.include_disposition_details)
        self.assertEqual((args.details_limit, args.details_offset, args.days), (2, 3, 30))
        with (
            mock.patch.object(sys, "argv", ["observe", "--json", "report", "--include-disposition-details"]),
            mock.patch.object(observability, "assert_runtime_ready", side_effect=observability.RuntimeTransitionError("transition")),
            mock.patch.object(observability, "build_report", side_effect=AssertionError("must remain gated")),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(observability.main(), 2)
        self.assertEqual(json.loads(output.getvalue())["reason_code"], "RUNTIME_TRANSITION_INCOMPLETE")

    def test_human_label_allowed_during_managed_preflight_while_other_observe_paths_stay_gated(self) -> None:
        import agent_memory_env as env_mod

        preflight_status = {
            "ready": False,
            "phase": "preflight",
            "managed": True,
            "reason_code": "RUNTIME_TRANSITION_INCOMPLETE",
        }
        with (
            mock.patch.object(env_mod, "runtime_transition_status", return_value=preflight_status),
            mock.patch.object(env_mod, "managed_runtime_integrity", return_value={"ok": True}),
        ):
            self.assertEqual(env_mod.assert_runtime_ready("observe-human-label"), preflight_status)
            with self.assertRaises(env_mod.RuntimeTransitionError):
                env_mod.assert_runtime_ready("observe")
        with (
            mock.patch.object(env_mod, "runtime_transition_status", return_value=preflight_status),
            mock.patch.object(env_mod, "managed_runtime_integrity", return_value={"ok": False}),
        ):
            with self.assertRaises(env_mod.RuntimeTransitionError):
                env_mod.assert_runtime_ready("observe-human-label")

        seen_commands: list[str] = []

        def fake_ready(cmd: str, **_kwargs: object) -> dict[str, object]:
            seen_commands.append(cmd)
            if cmd != "observe-human-label":
                raise observability.RuntimeTransitionError("transition")
            return preflight_status

        with (
            mock.patch.object(
                sys,
                "argv",
                [
                    "observe", "--actor", "human", "--json", "label",
                    "--task-hash", "a" * 64, "--subject-actor", "antigravity",
                    "--kind", "verify", "--value", "yes", "--labeler-kind", "human",
                    "--memory-id", "b" * 64, "--content-sha256", "c" * 64,
                    "--task-class", "existing_project",
                ],
            ),
            mock.patch.object(observability, "assert_runtime_ready", side_effect=fake_ready),
            mock.patch.object(observability, "record_declared_event", return_value="evt-1"),
            contextlib.redirect_stdout(io.StringIO()) as ok_out,
        ):
            self.assertEqual(observability.main(), 0)
        self.assertTrue(json.loads(ok_out.getvalue())["ok"])
        self.assertEqual(seen_commands, ["observe-human-label"])

        seen_commands.clear()
        with (
            mock.patch.object(
                sys,
                "argv",
                [
                    "observe", "--actor", "migration", "--json", "label",
                    "--task-hash", "a" * 64, "--subject-actor", "antigravity",
                    "--kind", "verify", "--value", "yes", "--labeler-kind", "independent_model",
                    "--labeler-ref", "ref-1", "--memory-id", "b" * 64, "--content-sha256", "c" * 64,
                    "--task-class", "existing_project",
                ],
            ),
            mock.patch.object(observability, "assert_runtime_ready", side_effect=fake_ready),
            contextlib.redirect_stdout(io.StringIO()) as err_out,
        ):
            self.assertEqual(observability.main(), 2)
        self.assertEqual(json.loads(err_out.getvalue())["reason_code"], "RUNTIME_TRANSITION_INCOMPLETE")
        self.assertEqual(seen_commands, ["observe"])


if __name__ == "__main__":
    unittest.main()
