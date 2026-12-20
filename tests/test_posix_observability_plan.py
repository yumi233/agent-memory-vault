from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from tests.test_memory_observability import legacy_database, observability
from tests.test_posix_launchagent_policy import load_installer


class PosixObservabilityPlanTests(unittest.TestCase):
    def options(self, **overrides: object) -> Namespace:
        values = {
            "include_observability_details": False,
            "observability_since": "",
            "observability_details_limit": 100,
            "observability_details_offset": 0,
        }
        values.update(overrides)
        return Namespace(**values)

    def test_default_does_not_request_private_details(self) -> None:
        module = load_installer()
        self.assertIsNone(module.observability_plan_options(Namespace()))
        self.assertIsNone(module.observability_plan_options(self.options()))

    def test_diagnostics_require_explicit_bound_and_valid_pagination(self) -> None:
        module = load_installer()
        since = "2026-09-20T16:07:25+00:00"
        for options in (
            self.options(observability_since=since),
            self.options(include_observability_details=True),
            self.options(include_observability_details=True, observability_since="private-secret"),
            self.options(include_observability_details=True, observability_since="2026-09-20"),
            self.options(include_observability_details=True, observability_since=since, observability_details_limit=101),
            self.options(include_observability_details=True, observability_since=since, observability_details_offset=-1),
        ):
            with self.subTest(options=options):
                with self.assertRaises(module.PosixInstallError):
                    module.observability_plan_options(options)
        self.assertEqual(
            module.observability_plan_options(self.options(
                include_observability_details=True, observability_since=since,
                observability_details_limit=20, observability_details_offset=5,
            )),
            {"since": since, "details_limit": 20, "details_offset": 5},
        )

    def test_apply_rejects_diagnostics_before_any_transaction(self) -> None:
        module = load_installer()
        args = self.options(
            include_observability_details=True,
            observability_since="2026-09-20T16:07:25+00:00",
        )
        args.plan = False
        args.supersede_interrupted = ""
        args.json = True
        output = io.StringIO()
        with (
            mock.patch.object(module, "parse_args", return_value=args),
            mock.patch.object(module, "apply_with_orchestration_transaction") as apply,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(module.main(), 2)
        apply.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["reason_code"], "OBSERVABILITY_DETAILS_PLAN_ONLY")

    def test_source_plan_uses_real_readonly_reducer_without_runtime_publication(self) -> None:
        module = load_installer()
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp).resolve()
            state = root / "state.sqlite"
            memory_id = "a" * 64
            task_id = observability.task_ref("private-original-session", "codex")
            with contextlib.closing(legacy_database(state)) as conn:
                observability.ensure_schema(conn)
                for key in ("observability_enabled_at", "disposition_tracking_enabled_at"):
                    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, "2026-01-01T00:00:00+00:00"))
                observability._insert_event(conn, actor="codex", task_id=task_id,
                    event_type="task_seen", source="tool_observed", value="seen")
                observability._insert_event(conn, actor="codex", task_id=task_id,
                    event_type="search_completed", source="tool_observed", value="success",
                    memory_ids=[memory_id])
                observability._insert_event(conn, actor="codex", task_id=task_id,
                    event_type="task_completed", source="tool_observed", value="success")
                conn.commit()
            state.chmod(0o600)
            config_dir = root / "config"
            config_dir.mkdir(mode=0o700)
            config = config_dir / "agent-memory.toml"
            config.write_text(
                f'config_root = "{root.as_posix()}"\nstate_db = "{state.as_posix()}"\n'
                '[observability]\nenabled = true\n', encoding="utf-8",
            )
            config.chmod(0o600)
            before = hashlib.sha256(state.read_bytes()).hexdigest()
            environment = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_MEMORY_")}
            environment["AGENT_MEMORY_CONFIG_ROOT"] = str(root)
            environment["AGENT_MEMORY_CONFIG_FILE"] = str(config)
            result = module.source_observability_plan(
                Path(sys.executable), environment,
                since="2026-01-01T00:00:00+00:00", details_limit=1,
            )
            encoded = json.dumps(result)
            self.assertTrue(result["ok"])
            self.assertEqual(result["mutation"], "none")
            self.assertIn(task_id, encoded)
            self.assertIn(memory_id, encoded)
            self.assertNotIn("private-original-session", encoded)
            self.assertNotIn(str(root), encoded)
            self.assertEqual(before, hashlib.sha256(state.read_bytes()).hexdigest())
            self.assertFalse((config_dir / "runtime-manifest.json").exists())

    def test_relocate_home_prefix_backs_up_relocates_path_columns_only_and_is_idempotent(self) -> None:
        import sqlite3

        module = load_installer()
        with tempfile.TemporaryDirectory() as raw_tmp:
            base = Path(raw_tmp).resolve()
            old_home = base / "Users" / "alice"
            new_home = base / "Users" / "alice-mini"
            config_root = new_home / ".config" / "agent-memory"
            (config_root / "config").mkdir(parents=True, mode=0o700)
            (config_root / "backups").mkdir(parents=True, mode=0o700)
            anchor = config_root / "config" / "runtime-anchor.json"
            anchor.write_text(
                json.dumps({
                    "schema_version": 1,
                    "managed_runtime": True,
                    "runtime_root": f"{old_home}/.config/agent-memory",
                    "install_id": "a" * 64,
                }) + "\n",
                encoding="utf-8",
            )
            state_db = config_root / "state.sqlite"
            with contextlib.closing(sqlite3.connect(str(state_db))) as conn:
                conn.executescript(
                    """
                    CREATE TABLE memory_docs(path TEXT, summary TEXT);
                    CREATE TABLE memory_session_claims(path TEXT);
                    """
                )
                conn.execute(
                    "INSERT INTO memory_docs(path, summary) VALUES (?, ?)",
                    (f"{old_home}/obsidian/Agent记忆/A.md", f"prose mentions {old_home}/keep-literal"),
                )
                conn.execute(
                    "INSERT INTO memory_session_claims(path) VALUES (?)",
                    (f"{old_home}/obsidian/Agent记忆/A.md",),
                )
                conn.commit()
            bkp = config_root / "backups" / "relocate-test"
            args = Namespace(
                relocate_home_prefix=f"{old_home}:{new_home}",
                relocate_backup_dir=str(bkp),
            )
            paths = {"config_root": config_root, "state": state_db}
            spec = module.parse_relocate_home_prefix(args, paths, require_backup_dir=True)
            dry = module.relocate_home_prefix(spec, paths, dry_run=True)
            self.assertEqual(dry["pending_changes"], 3)
            self.assertFalse(bkp.exists())

            applied = module.relocate_home_prefix(spec, paths, dry_run=False)
            self.assertFalse(applied["reused"])
            self.assertTrue((bkp / "state.sqlite.pre-relocate").is_file())
            self.assertEqual(
                json.loads(anchor.read_text(encoding="utf-8"))["runtime_root"],
                str(config_root),
            )
            with contextlib.closing(sqlite3.connect(str(state_db))) as conn:
                doc_path, doc_summary = conn.execute("SELECT path, summary FROM memory_docs").fetchone()
                claim_path, = conn.execute("SELECT path FROM memory_session_claims").fetchone()
            self.assertEqual(doc_path, f"{new_home}/obsidian/Agent记忆/A.md")
            self.assertEqual(claim_path, f"{new_home}/obsidian/Agent记忆/A.md")
            self.assertEqual(doc_summary, f"prose mentions {old_home}/keep-literal")

            reused = module.relocate_home_prefix(spec, paths, dry_run=False)
            self.assertTrue(reused["reused"])


if __name__ == "__main__":
    unittest.main()
