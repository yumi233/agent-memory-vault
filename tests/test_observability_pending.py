from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_observability as observability
from tests.test_observability_disposition_details import isolated_ledger


class PendingDispositionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = isolated_ledger()
        self.addCleanup(self.conn.close)
        self.task_id = observability.task_ref("fixture-session", "codex")

    def event(self, event_type: str, value: str, *, memory_ids: tuple[str, ...] = (),
              versions: tuple[dict[str, object], ...] = (), actor: str = "codex",
              task_id: str = "", source: str = "tool_observed") -> str:
        return observability._insert_event(
            self.conn, actor=actor, task_id=task_id or self.task_id,
            event_type=event_type, source=source, value=value,
            memory_ids=memory_ids, memory_versions=versions,
        )

    def pending(self, **kwargs: object) -> dict[str, object]:
        return observability.build_task_pending(self.conn, "codex", self.task_id, **kwargs)

    def test_inflight_inventory_is_scoped_and_performs_only_reads(self) -> None:
        self.event("search_completed", "success", memory_ids=("1" * 64,))
        self.event("search_completed", "success", memory_ids=("2" * 64,), task_id="b" * 64)
        self.event("search_completed", "success", memory_ids=("3" * 64,), actor="claude")
        before = self.conn.total_changes
        statements: list[str] = []
        self.conn.set_trace_callback(statements.append)
        writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                  sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TRIGGER}
        self.conn.set_authorizer(lambda action, *_args: sqlite3.SQLITE_DENY if action in writes else sqlite3.SQLITE_OK)
        result = self.pending()
        self.assertTrue(result["ok"])
        self.assertTrue(result["available"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["memory_id"], "1" * 64)
        self.assertEqual(result["latest_successful_completion_event_id"], 0)
        self.assertEqual(self.conn.total_changes, before)
        self.assertTrue(all(statement.lstrip().upper().startswith(("SELECT", "PRAGMA")) for statement in statements))
        encoded = json.dumps(result)
        self.assertNotIn("fixture-session", encoded)
        self.assertNotIn("2" * 64, encoded)
        self.assertNotIn("3" * 64, encoded)

    def test_unknown_stays_unknown_and_does_not_become_rejected(self) -> None:
        memory_id = "1" * 64
        self.event("search_completed", "success", memory_ids=(memory_id,))
        self.event("adoption_declared", "unknown", source="agent_declared", memory_ids=(memory_id,))
        result = self.pending()
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["disposition_state"], "unknown")
        self.assertEqual(result["items"][0]["latest_disposition"]["value"], "unknown")

    def test_reused_thread_requires_new_cycle_declaration(self) -> None:
        memory_id = "1" * 64
        self.event("search_completed", "success", memory_ids=(memory_id,))
        self.event("adoption_declared", "reference_only", source="agent_declared", memory_ids=(memory_id,))
        self.event("task_completed", "success")
        self.assertEqual(self.pending()["total"], 0)
        self.event("search_completed", "success", memory_ids=(memory_id,))
        result = self.pending()
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["disposition_state"], "missing")
        self.assertEqual(result["items"][0]["latest_disposition"]["value"], "reference_only")
        self.event("adoption_declared", "rejected", source="human_declared", memory_ids=(memory_id,))
        self.assertEqual(self.pending()["total"], 0)

    def test_only_objectively_opened_versions_are_reported(self) -> None:
        memory_id = "1" * 64
        self.event("search_completed", "success", versions=({"memory_id": memory_id, "content_sha256": "a" * 64},))
        self.event("source_opened", "yes", versions=({"memory_id": memory_id, "content_sha256": "b" * 64},))
        self.event("opened_original_declared", "yes", source="agent_declared", versions=({"memory_id": memory_id, "content_sha256": "c" * 64},))
        row = self.pending()["items"][0]
        self.assertTrue(row["returned"])
        self.assertTrue(row["opened"])
        self.assertEqual(row["opened_content_sha256s"], ["b" * 64])

    def test_adopted_exact_version_resolves_pending_but_not_stale_guard(self) -> None:
        version = {"memory_id": "1" * 64, "content_sha256": "b" * 64,
                   "policy_state": "expired", "requires_live_verification": True}
        self.event("source_opened", "yes", versions=(version,))
        self.event("adoption_declared", "adopted", source="agent_declared", versions=(version,))
        self.assertEqual(self.pending()["total"], 0)
        rows = self.conn.execute("SELECT * FROM memory_use_events ORDER BY id").fetchall()
        states = observability.reduce_versioned_events(rows)
        self.assertTrue(next(iter(states.values()))["requires_live_verification"])

    def test_fingerprint_stable_across_reads_paging_and_completions(self) -> None:
        self.event("search_completed", "success", memory_ids=("1" * 64, "2" * 64, "3" * 64))
        first = self.pending(limit=2)
        second = self.pending(limit=2, offset=2)
        self.assertEqual(first["candidate_fingerprint"], second["candidate_fingerprint"])
        self.assertEqual(first["page"], {"limit": 2, "offset": 0, "returned": 2, "has_more": True})
        self.assertEqual(second["page"], {"limit": 2, "offset": 2, "returned": 1, "has_more": False})
        self.assertEqual([item["memory_id"] for item in first["items"] + second["items"]], [str(value) * 64 for value in range(1, 4)])
        self.event("task_completed", "success")
        self.assertEqual(first["candidate_fingerprint"], self.pending()["candidate_fingerprint"])
        self.event("search_completed", "success", memory_ids=("1" * 64,))
        self.assertNotEqual(first["candidate_fingerprint"], self.pending()["candidate_fingerprint"])
        self.assertEqual(self.pending(offset=20)["items"], [])

    def test_declaration_without_candidate_does_not_create_candidate(self) -> None:
        self.event("adoption_declared", "unknown", source="agent_declared", memory_ids=("1" * 64,))
        self.assertEqual(self.pending()["total"], 0)

    def test_private_extra_fields_are_not_projected(self) -> None:
        version = {"memory_id": "1" * 64, "content_sha256": "a" * 64,
                   "body": "PRIVATE-BODY", "path": "/private/source/example"}
        self.event("source_opened", "yes", versions=(version,))
        self.conn.execute("ALTER TABLE memory_use_events ADD COLUMN raw_body TEXT")
        self.conn.execute("UPDATE memory_use_events SET raw_body='PRIVATE-BODY'")
        encoded = json.dumps(self.pending())
        self.assertNotIn("PRIVATE-BODY", encoded)
        self.assertNotIn("/private/source/example", encoded)
        self.assertNotIn("raw_body", encoded)

    def test_corrupt_ledger_values_fail_closed_without_echo(self) -> None:
        self.event("search_completed", "success", memory_ids=("1" * 64,))
        self.conn.execute("UPDATE memory_use_events SET memory_ids_json=?", ('["PRIVATE-INVALID-ID"]',))
        with self.assertRaisesRegex(ValueError, "^observability_details_ledger_invalid$") as error:
            self.pending()
        self.assertNotIn("PRIVATE-INVALID-ID", str(error.exception))

    def test_pagination_and_identity_validation(self) -> None:
        for options in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"limit": True}, {"offset": False}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.pending(**options)
        for actor, task_id in (("external", self.task_id), ("codex", "raw-session"), ("codex", "")):
            with self.subTest(actor=actor, task_id=task_id), self.assertRaises(ValueError):
                observability.build_task_pending(self.conn, actor, task_id)

    def test_wrapper_identity_missing_disabled_and_unreadable_are_not_zero(self) -> None:
        for raw in ("", "memoryctl-invocation-fixture"):
            with self.subTest(raw=raw), mock.patch.object(observability, "connect") as connection:
                result = observability.task_pending_dispositions("codex", raw)
            connection.assert_not_called()
            self.assertFalse(result["available"])
            self.assertIsNone(result["total"])
            self.assertEqual(result["reason_code"], "CURRENT_TASK_ID_UNAVAILABLE")
            if raw:
                self.assertNotIn(raw, json.dumps(result))
        with mock.patch.object(observability, "observability_enabled", return_value=False):
            self.assertEqual(observability.task_pending_dispositions("codex", "fixture-session")["reason_code"], "OBSERVABILITY_DISABLED")
        with mock.patch.object(observability, "observability_enabled", return_value=True), mock.patch.object(
            observability, "STATE_DB"
        ) as state, mock.patch.object(observability, "connect", side_effect=sqlite3.DatabaseError("private-secret-body")):
            state.is_file.return_value = True
            result = observability.task_pending_dispositions("codex", "fixture-session")
        self.assertFalse(result["available"])
        self.assertIsNone(result["total"])
        self.assertNotIn("private-secret-body", json.dumps(result))

    def test_wrapper_requests_guarded_read_only_connection(self) -> None:
        self.event("search_completed", "success", memory_ids=("1" * 64,))
        with mock.patch.object(observability, "observability_enabled", return_value=True), mock.patch.object(
            observability, "STATE_DB"
        ) as state, mock.patch.object(observability, "connect", return_value=self.conn) as connection:
            state.is_file.return_value = True
            result = observability.task_pending_dispositions("codex", "fixture-session")
        connection.assert_called_once_with(timeout=1.0, read_only=True, side_effect_free_state=True)
        self.assertEqual(result["total"], 1)

    @staticmethod
    def file_snapshot(root: Path) -> dict[str, tuple[bytes, int, int, int]]:
        return {
            path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns, path.stat().st_ctime_ns)
            for path in root.iterdir() if path.is_file()
        }

    def copy_ledger(self, target: Path) -> None:
        self.conn.commit()
        with contextlib.closing(sqlite3.connect(target)) as connection:
            self.conn.backup(connection)
        if os.name == "posix":
            target.chmod(0o600)

    def test_actual_connector_does_not_create_wal_sidecars_or_change_files(self) -> None:
        self.event("search_completed", "success", memory_ids=("1" * 64,))
        with tempfile.TemporaryDirectory(prefix="pending-read-only-") as temporary:
            root = Path(temporary).resolve()
            state = root / "state.sqlite"
            self.copy_ledger(state)
            with contextlib.closing(sqlite3.connect(state)) as connection:
                connection.execute("PRAGMA journal_mode=WAL").fetchone()
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            self.assertFalse(Path(f"{state}-wal").exists())
            self.assertFalse(Path(f"{state}-shm").exists())
            before = self.file_snapshot(root)
            with mock.patch.object(observability, "STATE_DB", state), mock.patch.object(
                observability, "observability_enabled", return_value=True
            ), mock.patch.object(observability, "assert_runtime_ready") as guard, mock.patch.object(
                observability, "secure_sqlite_connect", wraps=observability.secure_sqlite_connect
            ) as connector:
                result = observability.task_pending_dispositions("codex", "fixture-session")
            self.assertTrue(result["available"])
            self.assertEqual(result["total"], 1)
            guard.assert_called_once_with("observe", side_effect_free_state=True)
            self.assertTrue(connector.call_args.kwargs["read_only"])
            self.assertTrue(connector.call_args.kwargs["side_effect_free"])
            self.assertEqual(self.file_snapshot(root), before)

    def test_actual_connector_active_wal_is_unavailable_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pending-active-wal-") as temporary:
            root = Path(temporary).resolve()
            state = root / "state.sqlite"
            self.copy_ledger(state)
            with contextlib.closing(sqlite3.connect(state)) as writer:
                writer.execute("PRAGMA journal_mode=WAL").fetchone()
                writer.execute("CREATE TABLE pending_wal_fixture(value TEXT)")
                writer.execute("INSERT INTO pending_wal_fixture VALUES ('committed-live-state')")
                writer.commit()
                self.assertGreater(Path(f"{state}-wal").stat().st_size, 32)
                before = self.file_snapshot(root)
                with mock.patch.object(observability, "STATE_DB", state), mock.patch.object(
                    observability, "observability_enabled", return_value=True
                ), mock.patch.object(observability, "assert_runtime_ready"):
                    result = observability.task_pending_dispositions("codex", "fixture-session")
                self.assertFalse(result["available"])
                self.assertIsNone(result["total"])
                self.assertEqual(result["reason_code"], "OBSERVABILITY_LEDGER_UNAVAILABLE")
                self.assertEqual(self.file_snapshot(root), before)

    def test_cli_pending_unavailable_is_nonzero_and_does_not_create_events(self) -> None:
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["observe", "--actor", "codex", "--json", "pending"]), mock.patch.dict(
            os.environ, {}, clear=True
        ), mock.patch.object(observability, "assert_runtime_ready") as guard, mock.patch.object(
            observability, "record_declared_event"
        ) as record, contextlib.redirect_stdout(output):
            code = observability.main()
        guard.assert_called_once_with("observe", side_effect_free_state=True)
        record.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIsNone(json.loads(output.getvalue())["total"])


if __name__ == "__main__":
    unittest.main()
